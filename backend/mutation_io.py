"""Owned, no-clobber filesystem primitives for managed mutations."""

from __future__ import annotations

import fcntl
import codecs
import errno
import hashlib
import json
import os
import re
import stat
import struct
import sys
import tempfile
import threading
import unicodedata
import uuid
import zipfile
import xml.etree.ElementTree as ElementTree
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from text_preview import (
    NormalizedLineSequence,
    OrderedBodyCoverage,
    lossless_legacy_text_fingerprint_bytes,
    ordered_body_coverage_with_refinement,
    strip_whitespace,
)


class MutationLockBusy(RuntimeError):
    pass


class SourceIdentityChanged(RuntimeError):
    pass


@dataclass(frozen=True)
class FileEvidence:
    dev: int
    ino: int
    ctime_ns: int = field(compare=False)
    size: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True)
class CopiedFile:
    source: Path
    destination: Path
    source_evidence: FileEvidence
    destination_evidence: FileEvidence


@dataclass(frozen=True)
class EpubContentEvidence:
    file_evidence: FileEvidence
    content_sha256: str
    member_count: int
    uncompressed_size: int


@dataclass(frozen=True)
class EpubSpineTextEvidence:
    file_evidence: FileEvidence
    text_sha256: str
    continuous_text_sha256: str
    text_chars: int
    spine_item_count: int
    identifiers: tuple[str, ...]
    titles: tuple[str, ...]
    creators: tuple[str, ...]
    publishers: tuple[str, ...]
    dates: tuple[str, ...]


@dataclass(frozen=True)
class ContainedTextEvidence:
    short_file_evidence: FileEvidence
    long_file_evidence: FileEvidence
    short_normalized_sha256: str
    long_normalized_sha256: str
    short_normalized_length: int
    long_normalized_length: int
    long_prefix_sha256: str | None
    ordered_anchor_count: int
    anchor_chars: int
    anchor_offset_span: int | None


@dataclass(frozen=True)
class OrderedTextEvidence:
    source_file_evidence: FileEvidence
    target_file_evidence: FileEvidence
    source_normalized_sha256: str
    target_normalized_sha256: str
    source_normalized_length: int
    target_normalized_length: int
    coverage: OrderedBodyCoverage
    copy_selection: dict | None = None


def contained_anchor_proof_sufficient(proof: ContainedTextEvidence) -> bool:
    return bool(
        proof.ordered_anchor_count == 5
        and proof.anchor_offset_span is not None
        and proof.anchor_offset_span
        <= max(4_096, proof.short_normalized_length // 1_000)
    )


_LOCK_REGISTRY = {}
_LOCK_REGISTRY_GUARD = threading.RLock()


def _safe_nfc_split(value):
    for index in range(len(value) - 1, -1, -1):
        if unicodedata.combining(value[index]) == 0:
            return value[:index], value[index:]
    return "", value


def _db_path(conn) -> Path:
    row = conn.execute("PRAGMA database_list").fetchone()
    if row is None or not row[2]:
        raise RuntimeError("mutation lock requires a file-backed state DB")
    return Path(row[2]).resolve()


def _lock_roots(conn, run_id=None):
    row = None
    if run_id:
        row = conn.execute(
            "SELECT house_root, temp_root FROM actual_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
    if row is None:
        # No run id, or a synthetic one (CLI purge-<uuid>): lock the roots
        # every managed writer of this DB uses, not a DB-path-only lock.
        row = conn.execute(
            """
            SELECT house_root, temp_root FROM actual_runs
            ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END,
                     approved_at DESC LIMIT 1
            """
        ).fetchone()
    if row is not None:
        return tuple(sorted((str(Path(row[0]).resolve()), str(Path(row[1]).resolve()))))
    return (str(_db_path(conn)),)


def _lock_path_for_roots(roots):
    key = hashlib.sha256("\0".join(roots).encode("utf-8")).hexdigest()
    directory = Path(tempfile.gettempdir()) / "file-check-dedup-locks"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(directory)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise RuntimeError(f"unsafe mutation lock directory: {directory}")
    return directory / f"{key}.lock"


def _open_lock_file(lock_path):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(lock_path, flags, 0o600)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        os.close(fd)
        raise RuntimeError(f"unsafe mutation lock file: {lock_path}")
    return fd


def _release_lock(key, fd, acquired):
    """Release one lock attempt.

    A failed attempt (another thread or process holds the lock) must not
    remove the holder's registry entry, or the holder loses reentrancy and
    its own nested acquisitions collide with its flock mid-command.
    """
    with _LOCK_REGISTRY_GUARD:
        held = _LOCK_REGISTRY.get(key)
        if held is not None and held["fd"] == fd and held["pid"] == os.getpid():
            _LOCK_REGISTRY.pop(key, None)
    try:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def mutation_lock(conn, owner: str, *, run_id=None):
    """Acquire the one non-blocking lock shared by every DB for the same roots."""
    lock_path = _lock_path_for_roots(_lock_roots(conn, run_id=run_id))
    key = str(lock_path)
    reentrant = None
    with _LOCK_REGISTRY_GUARD:
        held = _LOCK_REGISTRY.get(key)
        if (
            held and held["pid"] == os.getpid()
            and held["thread"] == threading.get_ident()
        ):
            if not held.get("command"):
                raise MutationLockBusy(
                    f"mutation lock is busy: {lock_path}; holder={held['owner']}"
                )
            held["depth"] += 1
            reentrant = held
    if reentrant is not None:
        try:
            yield lock_path
        finally:
            with _LOCK_REGISTRY_GUARD:
                reentrant["depth"] -= 1
        return
    fd = _open_lock_file(lock_path)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError as exc:
            os.lseek(fd, 0, os.SEEK_SET)
            holder = os.read(fd, 4096).decode("utf-8", "replace")
            raise MutationLockBusy(
                f"mutation lock is busy: {lock_path}; holder={holder or 'unknown'}"
            ) from exc
        payload = json.dumps(
            {"pid": os.getpid(), "owner": owner}, ensure_ascii=False, sort_keys=True
        ).encode("utf-8")
        os.ftruncate(fd, 0)
        os.write(fd, payload)
        os.fsync(fd)
        with _LOCK_REGISTRY_GUARD:
            _LOCK_REGISTRY[key] = {
                "pid": os.getpid(), "fd": fd, "depth": 1,
                "thread": threading.get_ident(), "owner": owner, "command": False,
            }
        yield lock_path
    finally:
        _release_lock(key, fd, acquired)


@contextmanager
def mutation_lock_for_roots(house_root, temp_root, owner):
    """Acquire the command-wide lock before an actual run has been activated."""
    roots = tuple(sorted((str(Path(house_root).resolve()), str(Path(temp_root).resolve()))))
    lock_path = _lock_path_for_roots(roots)
    key = str(lock_path)
    reentrant = None
    with _LOCK_REGISTRY_GUARD:
        held = _LOCK_REGISTRY.get(key)
        if (
            held and held["pid"] == os.getpid()
            and held["thread"] == threading.get_ident()
        ):
            if not held.get("command"):
                raise MutationLockBusy(
                    f"mutation lock is busy: {lock_path}; holder={held['owner']}"
                )
            held["depth"] += 1
            reentrant = held
    if reentrant is not None:
        try:
            yield lock_path
        finally:
            with _LOCK_REGISTRY_GUARD:
                reentrant["depth"] -= 1
        return
    fd = _open_lock_file(lock_path)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError as exc:
            raise MutationLockBusy(f"mutation lock is busy: {lock_path}") from exc
        payload = json.dumps(
            {"pid": os.getpid(), "owner": owner}, ensure_ascii=False, sort_keys=True
        ).encode("utf-8")
        os.ftruncate(fd, 0)
        os.write(fd, payload)
        os.fsync(fd)
        with _LOCK_REGISTRY_GUARD:
            _LOCK_REGISTRY[key] = {
                "pid": os.getpid(), "fd": fd, "depth": 1,
                "thread": threading.get_ident(), "owner": owner, "command": True,
            }
        yield lock_path
    finally:
        _release_lock(key, fd, acquired)


def assert_mutation_lock_held(conn, *, run_id=None):
    """Require the current process/thread to own the roots mutation lock."""
    lock_path = _lock_path_for_roots(_lock_roots(conn, run_id=run_id))
    with _LOCK_REGISTRY_GUARD:
        held = _LOCK_REGISTRY.get(str(lock_path))
        if not (
            held
            and held["pid"] == os.getpid()
            and held["thread"] == threading.get_ident()
            and held["depth"] > 0
        ):
            raise MutationLockBusy(
                f"mutation lock is not held by the current command: {lock_path}"
            )


def assert_mutation_lock_for_roots_held(house_root, temp_root):
    """Require ownership of the command lock for explicit pre-approval roots."""
    roots = tuple(
        sorted((str(Path(house_root).resolve()), str(Path(temp_root).resolve())))
    )
    lock_path = _lock_path_for_roots(roots)
    with _LOCK_REGISTRY_GUARD:
        held = _LOCK_REGISTRY.get(str(lock_path))
        if not (
            held
            and held["pid"] == os.getpid()
            and held["thread"] == threading.get_ident()
            and held["depth"] > 0
            and held.get("command")
        ):
            raise MutationLockBusy(
                f"mutation lock is not held by the current command: {lock_path}"
            )


def _identity(info, sha256: str) -> FileEvidence:
    return FileEvidence(
        dev=info.st_dev,
        ino=info.st_ino,
        ctime_ns=info.st_ctime_ns,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        sha256=sha256,
    )


def _hash_fd(fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return digest.hexdigest()


def _canonical_absolute(path):
    # Normalize only macOS's stable top-level aliases.  A general realpath()
    # here would follow an attacker-replaced intermediate symlink before the
    # component-wise O_NOFOLLOW walk gets a chance to reject it.
    absolute_text = os.path.abspath(os.fspath(path))
    if sys.platform == "darwin":
        if absolute_text == "/var" or absolute_text.startswith("/var/"):
            absolute_text = "/private" + absolute_text
        elif absolute_text == "/tmp" or absolute_text.startswith("/tmp/"):
            absolute_text = "/private" + absolute_text
    return Path(absolute_text)


def canonical_absolute_path(path):
    """Return a lexical absolute path with only stable macOS aliases folded."""
    return _canonical_absolute(path)


def _open_directory_nofollow(path, *, create=False, mode=0o755):
    """Open/create a directory one component at a time without following links."""
    parts = _canonical_absolute(path).parts
    fd = os.open(
        parts[0],
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        for component in parts[1:]:
            flags = (
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            )
            try:
                next_fd = os.open(component, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(component, mode=mode, dir_fd=fd)
                next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except Exception:
        os.close(fd)
        raise


def ensure_directory_nofollow(path, *, mode=0o755):
    fd = _open_directory_nofollow(path, create=True, mode=mode)
    os.close(fd)


def assert_private_directory_fd(directory_fd: int, *, mode: int = 0o700) -> None:
    """Require a pinned directory to be owned by this UID with exact private mode."""
    info = os.fstat(directory_fd)
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("pinned path is not a directory")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise RuntimeError("pinned directory is not owned by the current user")
    if stat.S_IMODE(info.st_mode) != mode:
        raise RuntimeError(
            f"pinned directory mode is not private: {oct(stat.S_IMODE(info.st_mode))}"
        )


def write_private_new(text: str, output) -> None:
    """Write a new 0600 file in a private (0700, own) directory: never an
    existing file or a symlink target (O_EXCL | O_NOFOLLOW, pinned parent).

    The one writer for review evidence, plans and results (Pro C11).
    """
    path = Path(output)
    with opened_directory_nofollow(path.parent) as directory:
        assert_private_directory_fd(directory)
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)


@contextmanager
def opened_directory_nofollow(path):
    """Yield a pinned directory descriptor after rejecting every symlink component."""
    fd = _open_directory_nofollow(path)
    try:
        yield fd
    finally:
        os.close(fd)


def _open_parent_nofollow(path, *, create=False):
    """Open every ancestor with openat/O_NOFOLLOW and return (parent_fd, leaf)."""
    absolute = _canonical_absolute(path)
    return _open_directory_nofollow(absolute.parent, create=create), absolute.name


def _open_regular_nofollow(path, flags=os.O_RDONLY):
    parent_fd, leaf = _open_parent_nofollow(path)
    try:
        fd = os.open(
            leaf,
            flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        return parent_fd, fd, leaf
    except Exception:
        os.close(parent_fd)
        raise


@contextmanager
def opened_regular_file_nofollow(path, flags=os.O_RDONLY):
    """Yield a pinned regular-file descriptor beneath no-follow ancestors."""
    parent_fd, fd, _leaf = _open_regular_nofollow(path, flags=flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"source is not a regular file: {path}")
        yield fd
    finally:
        os.close(fd)
        os.close(parent_fd)


def inspect_regular_file(path) -> FileEvidence:
    parent_fd, fd, _ = _open_regular_nofollow(path)
    try:
        return inspect_open_regular_file_fd(fd)
    finally:
        os.close(fd)
        os.close(parent_fd)


def inspect_open_regular_file_fd(fd: int) -> FileEvidence:
    """Hash a pinned file; ctime is recorded metadata, not a content identity."""
    def checked_info():
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError("pinned source is not a single-link regular file")
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise RuntimeError("pinned source is not owned by the current user")
        return info

    def content_identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    before = checked_info()
    sha256 = _hash_fd(fd)
    after = checked_info()
    if content_identity(before) != content_identity(after):
        raise SourceIdentityChanged("pinned source changed while read")
    return _identity(after, sha256)


def inspect_regular_file_at(directory_fd: int, leaf: str) -> FileEvidence:
    """Hash one owned leaf beneath an already pinned directory descriptor."""
    if not isinstance(leaf, str) or leaf in {"", ".", ".."} or Path(leaf).name != leaf:
        raise ValueError(f"expected a single file name, got: {leaf!r}")
    fd = os.open(
        leaf,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0),
        dir_fd=directory_fd,
    )
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise RuntimeError(f"source is not an owned regular file: {leaf}")
        sha256 = _hash_fd(fd)
        after = os.fstat(fd)
        before_identity = (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
        )
        after_identity = (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
        )
        if before_identity != after_identity:
            raise SourceIdentityChanged(f"source changed while read: {leaf}")
        return _identity(after, sha256)
    finally:
        os.close(fd)


def read_json_with_evidence(path, *, max_bytes: int | None = None):
    """Hash and parse JSON from the same pinned no-follow file descriptor."""
    parent_fd, fd, _ = _open_regular_nofollow(path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise RuntimeError(f"JSON evidence is not a regular file: {path}")
        if max_bytes is not None and before.st_size > int(max_bytes):
            raise RuntimeError(f"JSON evidence exceeds the size limit: {path}")
        raw = bytearray()
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            if max_bytes is not None and len(raw) + len(chunk) > int(max_bytes):
                raise RuntimeError(f"JSON evidence exceeds the size limit: {path}")
            digest.update(chunk)
            raw.extend(chunk)
        after = os.fstat(fd)
        if (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
        ) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
        ):
            raise SourceIdentityChanged(f"JSON evidence changed while read: {path}")
        evidence = _identity(after, digest.hexdigest())
        return evidence, json.loads(raw.decode("utf-8"))
    finally:
        os.close(fd)
        os.close(parent_fd)


def inspect_normalized_text(path):
    """Return source evidence and normalized SHA from one pinned no-follow fd."""
    parent_fd, fd, _ = _open_regular_nofollow(path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise RuntimeError(f"source is not a regular file: {path}")
        raw_sha = _hash_fd(fd)
        normalized_sha = None
        decode_errors = []
        prefix = os.pread(fd, 4, 0)
        if prefix.startswith(codecs.BOM_UTF16_LE):
            encodings = ("utf-16-le",)
        elif prefix.startswith(codecs.BOM_UTF16_BE):
            encodings = ("utf-16-be",)
        elif prefix.startswith(codecs.BOM_UTF8):
            encodings = ("utf-8-sig",)
        else:
            encodings = ("utf-8", "cp949")
        for encoding in encodings:
            os.lseek(fd, 0, os.SEEK_SET)
            decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
            digest = hashlib.sha256()
            carry = ""
            first = True
            try:
                while True:
                    raw = os.read(fd, 1024 * 1024)
                    if not raw:
                        break
                    normalized = unicodedata.normalize("NFC", carry + decoder.decode(raw))
                    emit, carry = _safe_nfc_split(normalized)
                    if first:
                        emit = emit.lstrip("\ufeff")
                        first = False
                    cleaned = strip_whitespace(emit)
                    if cleaned:
                        digest.update(cleaned.encode("utf-8"))
                final = unicodedata.normalize("NFC", carry + decoder.decode(b"", final=True))
                if first:
                    final = final.lstrip("\ufeff")
                final = strip_whitespace(final)
                if final:
                    digest.update(final.encode("utf-8"))
                normalized_sha = digest.hexdigest()
                break
            except UnicodeDecodeError as exc:
                decode_errors.append(f"{encoding}: {exc}")
        if normalized_sha is None:
            if before.st_size > 256 * 1024 * 1024:
                raise RuntimeError("text decode failed: " + "; ".join(decode_errors))
            os.lseek(fd, 0, os.SEEK_SET)
            raw = bytearray()
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                raw.extend(chunk)
            legacy = lossless_legacy_text_fingerprint_bytes(raw)
            if legacy is None:
                raise RuntimeError("text decode failed: " + "; ".join(decode_errors))
            normalized_sha = legacy["normalized_sha256"]
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
        ):
            raise SourceIdentityChanged(f"source changed during normalized hash: {path}")
        return _identity(after, raw_sha), normalized_sha
    finally:
        os.close(fd)
        os.close(parent_fd)


def _iter_normalized_chunks_from_fd(fd: int, encoding: str):
    os.lseek(fd, 0, os.SEEK_SET)
    decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
    carry = ""
    first = True
    while True:
        raw = os.read(fd, 1024 * 1024)
        if not raw:
            break
        normalized = unicodedata.normalize("NFC", carry + decoder.decode(raw))
        emit, carry = _safe_nfc_split(normalized)
        if first:
            emit = emit.lstrip("\ufeff")
            first = False
        cleaned = strip_whitespace(emit)
        if cleaned:
            yield cleaned
    final = unicodedata.normalize("NFC", carry + decoder.decode(b"", final=True))
    if first:
        final = final.lstrip("\ufeff")
    final = strip_whitespace(final)
    if final:
        yield final


def _normalized_metrics_from_fd(fd: int, encoding: str, *, prefix_chars=None):
    """Hash one pinned text descriptor and optionally checkpoint a character prefix."""
    digest = hashlib.sha256()
    prefix_digest = hashlib.sha256() if prefix_chars is not None else None
    prefix_remaining = int(prefix_chars or 0)
    normalized_length = 0
    for cleaned in _iter_normalized_chunks_from_fd(fd, encoding):
        digest.update(cleaned.encode("utf-8"))
        normalized_length += len(cleaned)
        if prefix_digest is not None and prefix_remaining > 0:
            piece = cleaned[:prefix_remaining]
            if piece:
                prefix_digest.update(piece.encode("utf-8"))
                prefix_remaining -= len(piece)
    checkpoint = None
    if prefix_digest is not None and prefix_remaining == 0:
        checkpoint = prefix_digest.hexdigest()
    return digest.hexdigest(), normalized_length, checkpoint


def _normalized_metrics_with_fallback(fd: int, *, prefix_chars=None):
    prefix = os.pread(fd, 4, 0)
    if prefix.startswith(codecs.BOM_UTF16_LE):
        encodings = ("utf-16-le",)
    elif prefix.startswith(codecs.BOM_UTF16_BE):
        encodings = ("utf-16-be",)
    elif prefix.startswith(codecs.BOM_UTF8):
        encodings = ("utf-8-sig",)
    else:
        encodings = ("utf-8", "cp949")
    errors = []
    for encoding in encodings:
        try:
            metrics = _normalized_metrics_from_fd(
                fd, encoding, prefix_chars=prefix_chars
            )
            return (*metrics, encoding)
        except UnicodeDecodeError as exc:
            errors.append(f"{encoding}: {exc}")
    raise RuntimeError("text decode failed: " + "; ".join(errors))


def _normalized_position_anchors(fd, encoding, total_length, *, count=5):
    anchor_chars = min(16_384, max(2_048, int(total_length) // 40))
    if total_length < anchor_chars * 8:
        return [], anchor_chars
    starts = [
        max(0, min(total_length - anchor_chars, total_length * step // 10 - anchor_chars // 2))
        for step in (1, 3, 5, 7, 9)[:count]
    ]
    parts = [[] for _ in starts]
    offset = 0
    for chunk in _iter_normalized_chunks_from_fd(fd, encoding):
        chunk_end = offset + len(chunk)
        for index, start in enumerate(starts):
            end = start + anchor_chars
            local_start = max(0, start - offset)
            local_end = min(len(chunk), end - offset)
            if local_end > local_start:
                parts[index].append(chunk[local_start:local_end])
        offset = chunk_end
    anchors = [
        (start, "".join(piece)) for start, piece in zip(starts, parts)
    ]
    if any(len(anchor) != anchor_chars for _, anchor in anchors):
        return [], anchor_chars
    return anchors, anchor_chars


def _normalized_anchor_occurrences(fd, encoding, anchors):
    occurrences = [[] for _ in anchors]
    max_anchor = max((len(anchor) for _, anchor in anchors), default=1)
    search_tail = ""
    offset = 0
    for chunk in _iter_normalized_chunks_from_fd(fd, encoding):
        window = search_tail + chunk
        base_position = offset - len(search_tail)
        for anchor_index, (_, needle) in enumerate(anchors):
            start = 0
            while len(occurrences[anchor_index]) < 2:
                found = window.find(needle, start)
                if found < 0:
                    break
                absolute = base_position + found
                if not occurrences[anchor_index] or occurrences[anchor_index][-1] != absolute:
                    occurrences[anchor_index].append(absolute)
                start = found + 1
        search_tail = window[-(max_anchor - 1):] if max_anchor > 1 else ""
        offset += len(chunk)
    return occurrences


def _normalized_line_sequence_from_fd(fd, encoding, path, info):
    lines = []
    weights = []
    first = True
    duplicate = os.dup(fd)
    try:
        os.lseek(duplicate, 0, os.SEEK_SET)
        with os.fdopen(
            duplicate, "r", encoding=encoding, errors="strict", newline=None
        ) as stream:
            duplicate = None
            for raw_line in stream:
                if first:
                    raw_line = raw_line.lstrip("\ufeff")
                    first = False
                token = strip_whitespace(unicodedata.normalize("NFC", raw_line))
                if not token:
                    continue
                lines.append(token)
                weights.append(len(token))
    finally:
        if duplicate is not None:
            os.close(duplicate)
    return NormalizedLineSequence(
        path=str(path),
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        dev=info.st_dev,
        ino=info.st_ino,
        ctime_ns=info.st_ctime_ns,
        lines=tuple(lines),
        weights=tuple(weights),
        total_chars=sum(weights),
        read_bytes=info.st_size,
    )


def inspect_ordered_text(source_path, target_path, *, with_copy_selection=False) -> OrderedTextEvidence:
    """Revalidate one directional 95% ordered-body proof on pinned TXT files."""
    source_parent_fd, source_fd, _ = _open_regular_nofollow(source_path)
    target_parent_fd = target_fd = None
    try:
        target_parent_fd, target_fd, _ = _open_regular_nofollow(target_path)
        source_before = os.fstat(source_fd)
        target_before = os.fstat(target_fd)
        if not stat.S_ISREG(source_before.st_mode) or not stat.S_ISREG(
            target_before.st_mode
        ):
            raise RuntimeError("ordered text endpoints must be regular files")

        source_raw_sha = _hash_fd(source_fd)
        target_raw_sha = _hash_fd(target_fd)
        (
            source_sha,
            source_length,
            _,
            source_encoding,
        ) = _normalized_metrics_with_fallback(source_fd)
        (
            target_sha,
            target_length,
            _,
            target_encoding,
        ) = _normalized_metrics_with_fallback(target_fd)
        selection = None
        if source_sha == target_sha and source_length == target_length:
            # The auditor already treats exact normalized equality as a
            # complete ordered-body proof without allocating an LCS graph.
            # Revalidation has just recomputed both full normalized digests
            # from pinned descriptors, so use the same exact proof here. This
            # preserves the 500k-node ceiling for merely similar texts while
            # allowing very large whitespace/encoding-only equivalents to
            # reach their journaled automatic disposition.
            coverage = OrderedBodyCoverage(
                source_chars=source_length,
                target_chars=target_length,
                source_lines=0,
                target_lines=0,
                matched_chars=source_length,
                matched_lines=0,
                coverage_ppm=1_000_000,
                max_unmatched_chars=0,
                repetitive_source_chars=0,
            )
        else:
            source_lines = _normalized_line_sequence_from_fd(
                source_fd, source_encoding, source_path, source_before
            )
            target_lines = _normalized_line_sequence_from_fd(
                target_fd, target_encoding, target_path, target_before
            )
            if with_copy_selection:
                from copy_selection import assess_copy_pair
                selection = assess_copy_pair(source_lines, target_lines)
                coverage = OrderedBodyCoverage(**selection["left_to_right"])
            else:
                coverage = ordered_body_coverage_with_refinement(source_lines, target_lines)

        source_after = os.fstat(source_fd)
        target_after = os.fstat(target_fd)
        for label, before, after in (
            ("source", source_before, source_after),
            ("target", target_before, target_after),
        ):
            if (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
            ) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
            ):
                raise SourceIdentityChanged(
                    f"{label} source changed during ordered-text proof"
                )
        return OrderedTextEvidence(
            source_file_evidence=_identity(source_after, source_raw_sha),
            target_file_evidence=_identity(target_after, target_raw_sha),
            source_normalized_sha256=source_sha,
            target_normalized_sha256=target_sha,
            source_normalized_length=source_length,
            target_normalized_length=target_length,
            coverage=coverage,
            copy_selection=selection,
        )
    finally:
        if target_fd is not None:
            os.close(target_fd)
        if target_parent_fd is not None:
            os.close(target_parent_fd)
        os.close(source_fd)
        os.close(source_parent_fd)


def inspect_contained_text(short_path, long_path) -> ContainedTextEvidence:
    """Collect pinned prefix and distributed-anchor evidence for two TXT files.

    Both files remain pinned by no-follow descriptors for the complete read.  The
    returned prefix digest is only populated when the long file actually reaches
    the short normalized character length.
    """
    short_parent_fd, short_fd, _ = _open_regular_nofollow(short_path)
    long_parent_fd = long_fd = None
    try:
        long_parent_fd, long_fd, _ = _open_regular_nofollow(long_path)
        short_before = os.fstat(short_fd)
        long_before = os.fstat(long_fd)
        if not stat.S_ISREG(short_before.st_mode) or not stat.S_ISREG(long_before.st_mode):
            raise RuntimeError("contained text endpoints must be regular files")

        short_raw_sha = _hash_fd(short_fd)
        long_raw_sha = _hash_fd(long_fd)
        short_sha, short_length, _, short_encoding = _normalized_metrics_with_fallback(
            short_fd
        )
        long_sha, long_length, prefix_sha, long_encoding = _normalized_metrics_with_fallback(
            long_fd, prefix_chars=short_length
        )
        anchors, anchor_chars = _normalized_position_anchors(
            short_fd, short_encoding, short_length
        )
        occurrences = _normalized_anchor_occurrences(
            long_fd, long_encoding, anchors
        ) if anchors else []
        unique_ordered = bool(
            anchors
            and all(len(items) == 1 for items in occurrences)
            and all(
                occurrences[index][0] < occurrences[index + 1][0]
                for index in range(len(occurrences) - 1)
            )
        )
        offsets = [
            matches[0] - anchors[index][0]
            for index, matches in enumerate(occurrences)
        ] if unique_ordered else []
        offset_span = max(offsets) - min(offsets) if offsets else None

        short_after = os.fstat(short_fd)
        long_after = os.fstat(long_fd)
        for label, before, after in (
            ("short", short_before, short_after),
            ("long", long_before, long_after),
        ):
            if (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
            ) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
            ):
                raise SourceIdentityChanged(
                    f"{label} source changed during contained-text proof"
                )
        return ContainedTextEvidence(
            short_file_evidence=_identity(short_after, short_raw_sha),
            long_file_evidence=_identity(long_after, long_raw_sha),
            short_normalized_sha256=short_sha,
            long_normalized_sha256=long_sha,
            short_normalized_length=short_length,
            long_normalized_length=long_length,
            long_prefix_sha256=prefix_sha,
            ordered_anchor_count=len(anchors) if unique_ordered else 0,
            anchor_chars=anchor_chars,
            anchor_offset_span=offset_span,
        )
    finally:
        if long_fd is not None:
            os.close(long_fd)
        if long_parent_fd is not None:
            os.close(long_parent_fd)
        os.close(short_fd)
        os.close(short_parent_fd)


def _unique_epub_member_pairs(archive, infos, normalized_names, *, budget=None):
    """Return one member per normalized name after proving duplicates equal.

    Some EPUB writers append the same package member more than once. ZIP readers
    then disagree about which central-directory entry wins. Treat that layout as
    unambiguous only when every entry for the normalized name has identical
    bytes. Conflicting duplicates remain a hard error. Duplicate validation is
    charged to the caller's read budget and never extracts archive members.
    """

    if len(infos) != len(normalized_names):
        raise ValueError("EPUB member/name length mismatch")
    grouped = defaultdict(list)
    for normalized_name, info in zip(normalized_names, infos):
        if info.flag_bits & 0x1:
            raise RuntimeError("encrypted EPUB member is unsupported")
        member_mode = (info.external_attr >> 16) & 0o170000
        if member_mode == stat.S_IFLNK:
            raise RuntimeError("EPUB symlink member is unsupported")
        grouped[normalized_name].append(info)

    duplicate_read_bytes = sum(
        int(info.file_size)
        for group in grouped.values() if len(group) > 1
        for info in group
    )
    if budget is not None and duplicate_read_bytes:
        budget.reserve_pass(duplicate_read_bytes)

    unique = []
    for normalized_name, group in grouped.items():
        if len(group) > 1:
            expected_size = int(group[0].file_size)
            if any(int(info.file_size) != expected_size for info in group[1:]):
                raise RuntimeError(
                    "EPUB contains conflicting duplicate normalized member name: "
                    f"{normalized_name}"
                )
            digests = set()
            for info in group:
                digest = hashlib.sha256()
                consumed = 0
                with archive.open(info, "r") as member:
                    while True:
                        chunk = member.read(1024 * 1024)
                        if not chunk:
                            break
                        consumed += len(chunk)
                        if budget is not None:
                            budget.consume(len(chunk))
                        digest.update(chunk)
                if consumed != int(info.file_size):
                    raise RuntimeError(
                        f"EPUB member size changed while read: {normalized_name}"
                    )
                digests.add(digest.digest())
            if len(digests) != 1:
                raise RuntimeError(
                    "EPUB contains conflicting duplicate normalized member name: "
                    f"{normalized_name}"
                )
        unique.append((normalized_name, group[0]))
    return sorted(unique, key=lambda item: item[0])


def inspect_epub_content(
    path,
    *,
    max_members=10_000,
    max_file_bytes=None,
    max_uncompressed_bytes=1024 * 1024 * 1024,
    budget=None,
):
    """Hash normalized EPUB member names and uncompressed bytes, not ZIP headers.

    ZIP timestamps, compression levels, central-directory layout, and comments do
    not affect this digest.  The archive is never extracted.  Duplicate member
    names, encrypted members, symlinks, and expansion-limit violations fail
    closed so this digest can be used as mutation evidence.
    """

    parent_fd, fd, _ = _open_regular_nofollow(path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise RuntimeError(f"source is not a regular file: {path}")
        if max_file_bytes is not None and before.st_size > int(max_file_bytes):
            raise RuntimeError(
                f"EPUB file limit exceeded: {before.st_size}>{int(max_file_bytes)}"
            )
        if budget is not None:
            budget.reserve_pass(before.st_size)
        raw_sha = _hash_fd(fd)
        if budget is not None:
            budget.consume(before.st_size)
        os.lseek(fd, 0, os.SEEK_SET)
        with os.fdopen(os.dup(fd), "rb", closefd=True) as stream:
            with zipfile.ZipFile(stream) as archive:
                infos = [info for info in archive.infolist() if not info.is_dir()]
                if len(infos) > int(max_members):
                    raise RuntimeError(
                        f"EPUB member limit exceeded: {len(infos)}>{max_members}"
                    )
                normalized_names = [
                    unicodedata.normalize("NFC", info.filename) for info in infos
                ]
                archive_uncompressed_size = sum(
                    int(info.file_size) for info in infos
                )
                if archive_uncompressed_size > int(max_uncompressed_bytes):
                    raise RuntimeError(
                        "EPUB uncompressed limit exceeded: "
                        f"{archive_uncompressed_size}>{max_uncompressed_bytes}"
                    )
                ordered = _unique_epub_member_pairs(
                    archive, infos, normalized_names, budget=budget
                )
                uncompressed_size = sum(
                    int(info.file_size) for _name, info in ordered
                )
                if budget is not None:
                    budget.reserve_pass(uncompressed_size)

                digest = hashlib.sha256()
                for normalized_name, info in ordered:
                    name_bytes = normalized_name.encode("utf-8", "surrogatepass")
                    digest.update(struct.pack(">Q", len(name_bytes)))
                    digest.update(name_bytes)
                    digest.update(struct.pack(">Q", int(info.file_size)))
                    consumed = 0
                    with archive.open(info, "r") as member:
                        while True:
                            chunk = member.read(1024 * 1024)
                            if not chunk:
                                break
                            consumed += len(chunk)
                            if budget is not None:
                                budget.consume(len(chunk))
                            digest.update(chunk)
                    if consumed != int(info.file_size):
                        raise RuntimeError(
                            f"EPUB member size changed while read: {normalized_name}"
                        )

        after = os.fstat(fd)
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise SourceIdentityChanged(f"source changed during EPUB hash: {path}")
        return EpubContentEvidence(
            file_evidence=_identity(after, raw_sha),
            content_sha256=digest.hexdigest(),
            member_count=len(ordered),
            uncompressed_size=uncompressed_size,
        )
    finally:
        os.close(fd)
        os.close(parent_fd)


_EPUB_READING_STATE_MEMBERS = frozenset({
    "meta-inf/calibre_bookmarks.txt",
})


def _canonical_opf_reading_structure(raw: bytes) -> bytes:
    """Canonicalize the OPF package while excluding descriptive metadata.

    Title, UUID, modification date and editor-version changes do not alter the
    readable book.  Manifest membership, spine order, guide/bindings and every
    other package structure remain part of the proof.
    """

    root = ElementTree.fromstring(raw)

    def local_name(value):
        return str(value).rsplit("}", 1)[-1]

    if local_name(root.tag) != "package":
        raise RuntimeError("EPUB OPF root is not package")

    def canonical(node, *, package_root=False):
        attributes = []
        for key, value in node.attrib.items():
            if package_root and local_name(key) == "unique-identifier":
                continue
            attributes.append((
                unicodedata.normalize("NFC", str(key)),
                unicodedata.normalize("NFC", str(value)).strip(),
            ))
        children = [
            canonical(child)
            for child in list(node)
            if not (package_root and local_name(child.tag) == "metadata")
        ]
        return (
            unicodedata.normalize("NFC", str(node.tag)),
            sorted(attributes),
            unicodedata.normalize("NFC", str(node.text or "")).strip(),
            children,
        )

    return json.dumps(
        canonical(root, package_root=True),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def inspect_epub_reading_payload(
    path,
    *,
    max_members=10_000,
    max_file_bytes=None,
    max_uncompressed_bytes=1024 * 1024 * 1024,
    budget=None,
):
    """Hash the complete readable EPUB payload, ignoring known reading state.

    This is a secondary equality proof for archives whose strict content hash
    differs.  It ignores only Calibre bookmark state and descriptive OPF
    metadata; all reading resources, images, styles, navigation and spine
    structure must remain identical.
    """

    parent_fd, fd, _ = _open_regular_nofollow(path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise RuntimeError(f"source is not a regular file: {path}")
        if max_file_bytes is not None and before.st_size > int(max_file_bytes):
            raise RuntimeError(
                f"EPUB file limit exceeded: {before.st_size}>{int(max_file_bytes)}"
            )
        if budget is not None:
            budget.reserve_pass(before.st_size)
        raw_sha = _hash_fd(fd)
        if budget is not None:
            budget.consume(before.st_size)
        os.lseek(fd, 0, os.SEEK_SET)
        with os.fdopen(os.dup(fd), "rb", closefd=True) as stream:
            with zipfile.ZipFile(stream) as archive:
                infos = [info for info in archive.infolist() if not info.is_dir()]
                if len(infos) > int(max_members):
                    raise RuntimeError(
                        f"EPUB member limit exceeded: {len(infos)}>{max_members}"
                    )
                normalized_names = [
                    unicodedata.normalize("NFC", info.filename) for info in infos
                ]
                archive_uncompressed_size = sum(
                    int(info.file_size) for info in infos
                )
                if archive_uncompressed_size > int(max_uncompressed_bytes):
                    raise RuntimeError(
                        "EPUB uncompressed limit exceeded: "
                        f"{archive_uncompressed_size}>{max_uncompressed_bytes}"
                    )
                ordered = _unique_epub_member_pairs(
                    archive, infos, normalized_names, budget=budget
                )
                uncompressed_size = sum(
                    int(info.file_size) for _name, info in ordered
                )
                if budget is not None:
                    budget.reserve_pass(uncompressed_size)

                digest = hashlib.sha256()
                included_members = 0
                for normalized_name, info in ordered:
                    folded_name = normalized_name.casefold()
                    if folded_name in _EPUB_READING_STATE_MEMBERS:
                        consumed = 0
                        with archive.open(info, "r") as member:
                            while True:
                                chunk = member.read(1024 * 1024)
                                if not chunk:
                                    break
                                consumed += len(chunk)
                                if budget is not None:
                                    budget.consume(len(chunk))
                        if consumed != int(info.file_size):
                            raise RuntimeError(
                                f"EPUB member size changed while read: {normalized_name}"
                            )
                        continue
                    name_bytes = normalized_name.encode("utf-8", "surrogatepass")
                    digest.update(struct.pack(">Q", len(name_bytes)))
                    digest.update(name_bytes)
                    if folded_name.endswith(".opf"):
                        if int(info.file_size) > 16 * 1024 * 1024:
                            raise RuntimeError("EPUB OPF member exceeds structural limit")
                        with archive.open(info, "r") as member:
                            raw = member.read()
                        if len(raw) != int(info.file_size):
                            raise RuntimeError(
                                f"EPUB member size changed while read: {normalized_name}"
                            )
                        if budget is not None:
                            budget.consume(len(raw))
                        payload = _canonical_opf_reading_structure(raw)
                        digest.update(struct.pack(">Q", len(payload)))
                        digest.update(payload)
                    else:
                        digest.update(struct.pack(">Q", int(info.file_size)))
                        consumed = 0
                        with archive.open(info, "r") as member:
                            while True:
                                chunk = member.read(1024 * 1024)
                                if not chunk:
                                    break
                                consumed += len(chunk)
                                if budget is not None:
                                    budget.consume(len(chunk))
                                digest.update(chunk)
                        if consumed != int(info.file_size):
                            raise RuntimeError(
                                f"EPUB member size changed while read: {normalized_name}"
                            )
                    included_members += 1

        after = os.fstat(fd)
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise SourceIdentityChanged(f"source changed during EPUB payload hash: {path}")
        return EpubContentEvidence(
            file_evidence=_identity(after, raw_sha),
            content_sha256=digest.hexdigest(),
            member_count=included_members,
            uncompressed_size=uncompressed_size,
        )
    finally:
        os.close(fd)
        os.close(parent_fd)


class _EpubVisibleTextParser(HTMLParser):
    _HIDDEN = frozenset({"head", "script", "style", "template"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag.casefold() in self._HIDDEN:
            self.hidden_depth += 1

    def handle_startendtag(self, tag, attrs):
        return None

    def handle_endtag(self, tag):
        if tag.casefold() in self._HIDDEN and self.hidden_depth:
            self.hidden_depth -= 1

    def handle_data(self, data):
        if not self.hidden_depth:
            self.parts.append(data)


def _epub_member_name(value):
    value = unicodedata.normalize("NFC", str(value or ""))
    if not value or "\\" in value or "\x00" in value or value.startswith("/"):
        raise RuntimeError("EPUB contains an unsafe member path")
    parts = PurePosixPath(value).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError("EPUB contains an unsafe member path")
    return "/".join(parts)


def _tolerant_epub_href_member(opf_name, href):
    """Content maps only: a ``..`` href that still resolves inside the archive.

    Returns the normalized member name, or None for an external, empty or
    escaping reference. Never used for duplicate proof or mutations.
    """
    import posixpath

    split = urlsplit(str(href or ""))
    if split.scheme or split.netloc or not split.path:
        return None
    decoded = unicodedata.normalize("NFC", unquote(split.path))
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(opf_name), decoded))
    if joined in {"", ".", ".."} or joined.startswith(("../", "/")):
        return None
    return joined


def _epub_href_member(opf_name, href):
    split = urlsplit(str(href or ""))
    if split.scheme or split.netloc or not split.path:
        raise RuntimeError("EPUB manifest contains an external or empty href")
    decoded = unicodedata.normalize("NFC", unquote(split.path))
    combined = PurePosixPath(opf_name).parent / PurePosixPath(decoded)
    parts = combined.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError("EPUB manifest href escapes the package directory")
    return "/".join(parts)


def _epub_xml_local(value):
    return str(value).rsplit("}", 1)[-1].casefold()


def _epub_metadata_values(root, local_name):
    values = []
    for element in root.iter():
        if _epub_xml_local(element.tag) != local_name:
            continue
        value = unicodedata.normalize("NFC", " ".join("".join(
            element.itertext()
        ).split()))
        if value and value not in values:
            values.append(value)
    return tuple(values)


def _epub_identifier_key(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", value).casefold())


def _decode_epub_markup(raw):
    head = raw[:256]
    encoding = "utf-8-sig"
    match = re.search(br"encoding\s*=\s*['\"]\s*([A-Za-z0-9._-]+)", head, re.I)
    if match is not None:
        try:
            encoding = match.group(1).decode("ascii")
            codecs.lookup(encoding)
        except (LookupError, UnicodeDecodeError):
            raise RuntimeError("EPUB spine document declares an invalid encoding")
    try:
        return raw.decode(encoding, errors="strict")
    except UnicodeDecodeError:
        try:
            return raw.decode("utf-8-sig", errors="strict")
        except UnicodeDecodeError as exc:
            raise RuntimeError("EPUB spine document is not valid Unicode text") from exc


def _normalized_epub_visible_text(raw):
    parser = _EpubVisibleTextParser()
    parser.feed(_decode_epub_markup(raw))
    parser.close()
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", "".join(parser.parts)))


def inspect_epub_spine_text(
    path,
    *,
    max_members=10_000,
    max_file_bytes=None,
    max_uncompressed_bytes=1024 * 1024 * 1024,
    max_spine_member_bytes=64 * 1024 * 1024,
    budget=None,
    text_sink=None,
    structure_sink=None,
    markup_sink=None,
    tolerant=False,
):
    """Hash exact visible text in OPF spine order and return package identity.

    ``tolerant`` (content maps only, never duplicate proof) skips a spine item
    whose member is missing, a spine reference to no manifest item, a
    non-document spine item and a manifest item without or with a repeated
    id, and reports each in the structure's ``problems`` instead of failing.

    ``text_sink``, when given, receives each spine item's normalized visible
    text in reading order, one call per spine item (empty text included), so
    the content map uses the same normalization. ``structure_sink`` receives
    the manifest, spine and per-member CRC32/size from the archive directory
    (no extra decompression). ``markup_sink(member_name, raw)`` receives each
    spine document's markup (already read for the text) for reference scans.

    This deliberately ignores images, CSS and archive layout, so callers must
    also require matching stable package identifiers before treating the hash
    as duplicate proof. Every archive/member read remains no-follow, bounded,
    and tied to the source identity for mutation-time revalidation.
    """

    parent_fd, fd, _ = _open_regular_nofollow(path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise RuntimeError(f"source is not a regular file: {path}")
        if max_file_bytes is not None and before.st_size > int(max_file_bytes):
            raise RuntimeError(
                f"EPUB file limit exceeded: {before.st_size}>{int(max_file_bytes)}"
            )
        if budget is not None:
            budget.reserve_pass(before.st_size)
        raw_sha = _hash_fd(fd)
        if budget is not None:
            budget.consume(before.st_size)
        os.lseek(fd, 0, os.SEEK_SET)
        with os.fdopen(os.dup(fd), "rb", closefd=True) as stream:
            with zipfile.ZipFile(stream) as archive:
                infos = [info for info in archive.infolist() if not info.is_dir()]
                if len(infos) > int(max_members):
                    raise RuntimeError(
                        f"EPUB member limit exceeded: {len(infos)}>{max_members}"
                    )
                names = [_epub_member_name(info.filename) for info in infos]
                archive_uncompressed_size = sum(
                    int(info.file_size) for info in infos
                )
                if archive_uncompressed_size > int(max_uncompressed_bytes):
                    raise RuntimeError(
                        "EPUB uncompressed limit exceeded: "
                        f"{archive_uncompressed_size}>{max_uncompressed_bytes}"
                    )
                ordered = _unique_epub_member_pairs(
                    archive, infos, names, budget=budget
                )
                names = [name for name, _info in ordered]
                info_by_name = dict(ordered)

                def read_member(name, *, structural_limit=None):
                    info = info_by_name.get(name)
                    if info is None:
                        raise RuntimeError(f"EPUB required member is missing: {name}")
                    if structural_limit is not None and int(info.file_size) > structural_limit:
                        raise RuntimeError(f"EPUB structural member is too large: {name}")
                    if budget is not None:
                        budget.reserve_pass(int(info.file_size))
                    with archive.open(info, "r") as member:
                        raw = member.read()
                    if len(raw) != int(info.file_size):
                        raise RuntimeError(f"EPUB member size changed while read: {name}")
                    if budget is not None:
                        budget.consume(len(raw))
                    return raw

                container_names = [
                    name for name in names
                    if name.casefold() == "meta-inf/container.xml"
                ]
                opf_name = None
                if len(container_names) == 1:
                    container = ElementTree.fromstring(
                        read_member(container_names[0], structural_limit=1024 * 1024)
                    )
                    rootfiles = [
                        element for element in container.iter()
                        if _epub_xml_local(element.tag) == "rootfile"
                        and element.attrib.get("full-path")
                    ]
                    if not rootfiles:
                        raise RuntimeError("EPUB container has no rootfile")
                    preferred = next((
                        element for element in rootfiles
                        if element.attrib.get("media-type")
                        == "application/oebps-package+xml"
                    ), rootfiles[0])
                    opf_name = _epub_member_name(preferred.attrib["full-path"])
                else:
                    opf_names = [name for name in names if name.casefold().endswith(".opf")]
                    if len(opf_names) != 1:
                        raise RuntimeError("EPUB package document is ambiguous")
                    opf_name = opf_names[0]

                package = ElementTree.fromstring(
                    read_member(opf_name, structural_limit=16 * 1024 * 1024)
                )
                if _epub_xml_local(package.tag) != "package":
                    raise RuntimeError("EPUB OPF root is not package")
                manifest = {}
                problems = []
                for element in package.iter():
                    if _epub_xml_local(element.tag) != "item":
                        continue
                    item_id = str(element.attrib.get("id") or "")
                    if not item_id or item_id in manifest:
                        if not tolerant:
                            raise RuntimeError("EPUB manifest contains a missing/duplicate id")
                        problems.append({"kind": "manifest_id", "id": item_id,
                                         "href": str(element.attrib.get("href") or "")})
                        continue
                    href = element.attrib.get("href")
                    try:
                        member = _epub_href_member(opf_name, href)
                    except RuntimeError:
                        if not tolerant:
                            raise
                        member = _tolerant_epub_href_member(opf_name, href)
                        problems.append({"kind": "manifest_href", "id": item_id, "href": str(href or ""),
                                         "resolved": member})
                        if member is None:
                            continue
                    manifest[item_id] = (
                        member,
                        str(element.attrib.get("media-type") or "").casefold(),
                    )
                spine_ids = [
                    str(element.attrib.get("idref") or "")
                    for element in package.iter()
                    if _epub_xml_local(element.tag) == "itemref"
                ]
                if tolerant and any(not item_id for item_id in spine_ids):
                    problems.append({"kind": "spine_idref", "count": sum(1 for i in spine_ids if not i)})
                    spine_ids = [item_id for item_id in spine_ids if item_id]
                if not spine_ids or any(not item_id for item_id in spine_ids):
                    raise RuntimeError("EPUB spine is empty or malformed")

                digest = hashlib.sha256()
                continuous_digest = hashlib.sha256()
                text_chars = 0
                spine_count = 0
                read_spine = []
                for item_id in spine_ids:
                    if item_id not in manifest:
                        if tolerant:
                            problems.append({"kind": "spine_unknown_item", "id": item_id})
                            continue
                        raise RuntimeError("EPUB spine references a missing manifest item")
                    member_name, media_type = manifest[item_id]
                    if media_type not in {"application/xhtml+xml", "text/html"} and not (
                        member_name.casefold().endswith(".xhtml")
                        or member_name.casefold().endswith(".html")
                        or member_name.casefold().endswith(".htm")
                    ):
                        if tolerant:
                            problems.append({"kind": "spine_non_document", "id": item_id, "href": member_name})
                            continue
                        raise RuntimeError("EPUB spine contains a non-document item")
                    if tolerant and member_name not in info_by_name:
                        problems.append({"kind": "spine_member_missing", "id": item_id, "href": member_name})
                        continue
                    read_spine.append(item_id)
                    markup = read_member(member_name, structural_limit=int(max_spine_member_bytes))
                    if markup_sink is not None:
                        markup_sink(member_name, markup)
                    visible = _normalized_epub_visible_text(markup)
                    if text_sink is not None:
                        text_sink(visible)
                    encoded = visible.encode("utf-8")
                    digest.update(struct.pack(">Q", len(encoded)))
                    digest.update(encoded)
                    # A packaging-only cover/nav/section split changes the
                    # framed digest above. This second digest deliberately
                    # ignores item boundaries and is used only for a manual
                    # package-variant classification, never automatic removal.
                    continuous_digest.update(encoded)
                    text_chars += len(visible)
                    spine_count += 1
                if not read_spine:
                    raise RuntimeError("EPUB spine has no readable document")

                if structure_sink is not None:
                    structure_sink({
                        "manifest": [
                            {"id": item_id, "href": member, "media_type": media,
                             "crc32": info_by_name[member].CRC if member in info_by_name else None,
                             "size": info_by_name[member].file_size if member in info_by_name else None}
                            for item_id, (member, media) in sorted(manifest.items())
                        ],
                        "spine": [{"idref": item_id, "href": manifest[item_id][0]} for item_id in read_spine],
                        "problems": problems,
                        "member_count": len(names),
                        "members": sorted(names),
                    })
                identifiers = tuple(sorted({
                    _epub_identifier_key(value)
                    for value in _epub_metadata_values(package, "identifier")
                    if _epub_identifier_key(value)
                }))
                titles = _epub_metadata_values(package, "title")
                creators = _epub_metadata_values(package, "creator")
                publishers = _epub_metadata_values(package, "publisher")
                dates = _epub_metadata_values(package, "date")

        after = os.fstat(fd)
        if (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
        ) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
        ):
            raise SourceIdentityChanged(
                f"source changed during EPUB spine text hash: {path}"
            )
        return EpubSpineTextEvidence(
            file_evidence=_identity(after, raw_sha),
            text_sha256=digest.hexdigest(),
            continuous_text_sha256=continuous_digest.hexdigest(),
            text_chars=text_chars,
            spine_item_count=spine_count,
            identifiers=identifiers,
            titles=titles,
            creators=creators,
            publishers=publishers,
            dates=dates,
        )
    finally:
        os.close(fd)
        os.close(parent_fd)


def evidence_matches(left: FileEvidence, right: FileEvidence) -> bool:
    return (
        left.dev, left.ino, left.size, left.mtime_ns, left.sha256
    ) == (
        right.dev, right.ino, right.size, right.mtime_ns, right.sha256
    )


def atomic_publish_regular_file(source, destination):
    """Publish one verified regular file without following destination links."""
    source = Path(source)
    destination = Path(destination)
    source_evidence = inspect_regular_file(source)
    ensure_directory_nofollow(destination.parent)
    if destination.is_symlink():
        raise RuntimeError(f"publish destination is a symlink: {destination}")
    if destination.exists() and not destination.is_file():
        raise RuntimeError(f"publish destination is not a regular file: {destination}")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=destination.parent,
            prefix=f".{destination.name}.", suffix=".tmp", delete=False,
        ) as output, open(source, "rb") as input_file:
            temporary = Path(output.name)
            while True:
                chunk = input_file.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        temporary_evidence = inspect_regular_file(temporary)
        if temporary_evidence.sha256 != source_evidence.sha256:
            raise RuntimeError("publish source changed during copy")
        os.replace(temporary, destination)
        temporary = None
        if inspect_regular_file(destination).sha256 != source_evidence.sha256:
            raise RuntimeError("published file SHA-256 mismatch")
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
    return source_evidence


PARTIAL_COPY_PREFIX = ".fc-partial-"
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    getattr(errno, name) for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EMLINK", "EXDEV")
    if hasattr(errno, name)
)


_AT_FDCWD = -2 if sys.platform == "darwin" else -100


def rename_exclusive(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
    """rename() that fails instead of replacing an existing destination.

    Uses the kernel's atomic no-replace rename (macOS RENAME_EXCL, Linux
    RENAME_NOREPLACE). Where neither exists the call fails: a check-then-
    rename could replace a file created in between by a writer outside the
    roots lock (a sync tool, another process).
    """
    import ctypes
    import ctypes.util

    src_fd = _AT_FDCWD if src_dir_fd is None else src_dir_fd
    dst_fd = _AT_FDCWD if dst_dir_fd is None else dst_dir_fd
    if sys.platform == "darwin":
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        function, flag = getattr(libc, "renameatx_np", None), 0x00000004   # RENAME_EXCL
    else:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        function, flag = getattr(libc, "renameat2", None), 0x1            # RENAME_NOREPLACE
    if function is None:
        raise OSError(errno.ENOTSUP, "atomic no-replace rename is unavailable", str(destination))
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(src_fd, os.fsencode(source), dst_fd, os.fsencode(destination), flag) != 0:
        code = ctypes.get_errno()
        if code in {errno.EEXIST, errno.ENOTEMPTY}:
            raise FileExistsError(errno.EEXIST, "destination exists", str(destination))
        raise OSError(code, os.strerror(code), str(destination))


def _publish_no_clobber(parent_fd, temporary_leaf, destination_leaf):
    """Give a verified temporary file its final name without overwriting.

    A hard link fails with FileExistsError when the name is taken. Volumes
    without hard links fall back to a rename after an existence check; the
    caller holds the roots mutation lock, which excludes managed writers.
    """
    try:
        os.link(temporary_leaf, destination_leaf, src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd, follow_symlinks=False)
    except OSError as exc:
        if isinstance(exc, FileExistsError) or exc.errno not in _LINK_UNSUPPORTED_ERRNOS:
            raise
        rename_exclusive(temporary_leaf, destination_leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        return
    os.unlink(temporary_leaf, dir_fd=parent_fd)


def copy_no_clobber(source, destination, *, expected: FileEvidence | None = None):
    """Exclusively copy and verify a destination while leaving source intact.

    Bytes are written to a hidden temporary name beside the destination and
    published only after fsync and SHA verification, so an interrupted copy
    never leaves a truncated file under the final (scannable) name.
    """
    source = Path(source)
    destination = Path(destination)
    source_parent_fd, source_fd, source_leaf = _open_regular_nofollow(source)
    parent_fd = None
    destination_fd = None
    temporary_leaf = None
    temporary_identity = None
    published = False
    try:
        source_stat = os.fstat(source_fd)
        if not stat.S_ISREG(source_stat.st_mode):
            raise RuntimeError(f"source is not a regular file: {source}")
        source_evidence = _identity(source_stat, _hash_fd(source_fd))
        if expected is not None and not evidence_matches(source_evidence, expected):
            raise SourceIdentityChanged(f"source identity changed: {source}")

        parent_fd, destination_leaf = _open_parent_nofollow(destination, create=True)
        parent_stat = os.fstat(parent_fd)

        def assert_parent_path():
            current_parent = os.stat(destination.parent, follow_symlinks=False)
            if (current_parent.st_dev, current_parent.st_ino) != (
                parent_stat.st_dev, parent_stat.st_ino,
            ):
                raise SourceIdentityChanged(
                    f"destination parent identity changed: {destination.parent}"
                )

        assert_parent_path()
        try:
            os.stat(destination_leaf, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(errno.EEXIST, "destination exists", str(destination))
        temporary_leaf = f"{PARTIAL_COPY_PREFIX}{uuid.uuid4().hex}.tmp"
        destination_fd = os.open(
            temporary_leaf,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            stat.S_IMODE(source_stat.st_mode),
            dir_fd=parent_fd,
        )
        temporary_identity = os.fstat(destination_fd)
        while True:
            chunk = os.read(source_fd, 1024 * 1024)
            if not chunk:
                break
            view = memoryview(chunk)
            while view:
                written = os.write(destination_fd, view)
                view = view[written:]
        os.fsync(destination_fd)
        os.utime(
            temporary_leaf,
            ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns),
            dir_fd=parent_fd,
            follow_symlinks=False,
        )
        if _hash_fd(destination_fd) != source_evidence.sha256:
            raise RuntimeError(f"destination verification failed: {destination}")

        assert_parent_path()
        _publish_no_clobber(parent_fd, temporary_leaf, destination_leaf)
        published = True
        temporary_leaf = None
        os.fsync(parent_fd)
        destination_stat = os.fstat(destination_fd)
        destination_evidence = _identity(destination_stat, _hash_fd(destination_fd))
        if destination_evidence.sha256 != source_evidence.sha256:
            raise RuntimeError(f"destination verification failed: {destination}")
        current_destination = os.stat(
            destination_leaf, dir_fd=parent_fd, follow_symlinks=False
        )
        if (current_destination.st_dev, current_destination.st_ino) != (
            destination_evidence.dev, destination_evidence.ino,
        ) or current_destination.st_nlink != 1:
            raise SourceIdentityChanged(f"destination pathname identity changed: {destination}")
        current_source = os.stat(source_leaf, dir_fd=source_parent_fd, follow_symlinks=False)
        if (current_source.st_dev, current_source.st_ino, current_source.st_size, current_source.st_mtime_ns) != (
            source_evidence.dev, source_evidence.ino, source_evidence.size, source_evidence.mtime_ns,
        ):
            raise SourceIdentityChanged(f"source pathname identity changed: {source}")
        os.close(destination_fd)
        destination_fd = None
        return CopiedFile(source, destination, source_evidence, destination_evidence)
    except BaseException:
        # Also on KeyboardInterrupt/SystemExit: never leave our bytes behind.
        if destination_fd is not None:
            os.close(destination_fd)
        if parent_fd is not None and temporary_identity is not None:
            leaves = [temporary_leaf] if temporary_leaf else []
            # Also when publishing was cut short after the link but before
            # ``published`` was set: the inode check below removes only our
            # own copy, never a file someone else put at the final name.
            leaves.append(destination_leaf)
            for leaf in leaves:
                try:
                    current = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) == (
                        temporary_identity.st_dev, temporary_identity.st_ino
                    ):
                        os.unlink(leaf, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
        raise
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(source_fd)
        os.close(source_parent_fd)


def inspect_verified_destination(path, expected: FileEvidence) -> FileEvidence:
    """Verify owned destination bytes and identity, independently of ctime."""
    path = Path(path)
    with opened_directory_nofollow(path.parent) as parent_fd:
        parent_info = os.fstat(parent_fd)
        fd = os.open(
            path.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd
        )
        try:
            try:
                evidence = inspect_open_regular_file_fd(fd)
            except SourceIdentityChanged as exc:
                raise SourceIdentityChanged(f"{exc}: {path}") from exc
            if (
                evidence.dev, evidence.ino, evidence.size,
                evidence.mtime_ns, evidence.sha256,
            ) != (
                expected.dev, expected.ino, expected.size,
                expected.mtime_ns, expected.sha256,
            ):
                raise SourceIdentityChanged(f"destination pathname identity or content changed: {path}")
            final = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            if (
                final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_nlink,
            ) != (
                evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns, 1,
            ):
                raise SourceIdentityChanged(f"destination changed during verification: {path}")
            with opened_directory_nofollow(path.parent) as current_parent_fd:
                current_parent = os.fstat(current_parent_fd)
                current_leaf = os.stat(path.name, dir_fd=current_parent_fd, follow_symlinks=False)
            if (current_parent.st_dev, current_parent.st_ino) != (
                parent_info.st_dev, parent_info.st_ino,
            ) or (current_leaf.st_dev, current_leaf.st_ino, current_leaf.st_size, current_leaf.st_mtime_ns) != (
                evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns,
            ):
                raise SourceIdentityChanged(f"destination pathname changed during verification: {path}")
            return evidence
        finally:
            os.close(fd)


def consume_copied_source(copied: CopiedFile, *, guard=None):
    """Consume source only after the durable journal owns the copied destination.

    The application contract forbids external changes to managed roots while an
    actual command holds the global lock.  These checks additionally fail closed
    if a pathname replacement is observed at either endpoint.
    """
    inspect_verified_destination(copied.destination, copied.destination_evidence)
    source_now = inspect_regular_file(copied.source)
    if not evidence_matches(source_now, copied.source_evidence):
        raise SourceIdentityChanged(f"source identity changed: {copied.source}")
    if guard is not None:
        guard()
    unlink_owned(copied.source, expected=copied.source_evidence)
    return inspect_verified_destination(copied.destination, copied.destination_evidence)


def move_no_clobber(source, destination, *, expected: FileEvidence | None = None):
    """Compatibility wrapper for journaled recovery paths.

    New mutation sinks must call copy_no_clobber(), durably record destination
    evidence, then call consume_copied_source().
    """
    copied = copy_no_clobber(source, destination, expected=expected)
    destination_evidence = consume_copied_source(copied)
    return copied.source_evidence, destination_evidence


def unlink_owned(path, *, expected: FileEvidence):
    """Unlink only while the pathname still names the inspected inode/content."""
    path = Path(path)
    current = inspect_regular_file(path)
    if not evidence_matches(current, expected):
        raise SourceIdentityChanged(f"unlink source identity changed: {path}")
    parent_fd, leaf = _open_parent_nofollow(path)
    final = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    if (not stat.S_ISREG(final.st_mode) or final.st_nlink != 1
            or (hasattr(os, "getuid") and final.st_uid != os.getuid())
            or (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns) != (
        expected.dev, expected.ino, expected.size, expected.mtime_ns
    )):
        os.close(parent_fd)
        raise SourceIdentityChanged(f"unlink pathname identity changed: {path}")
    try:
        os.unlink(leaf, dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def unlink_owned_at(directory_fd: int, leaf: str, *, expected: FileEvidence):
    """Unlink one single-component owned file beneath a pinned directory FD."""
    current = inspect_regular_file_at(directory_fd, leaf)
    if not evidence_matches(current, expected):
        raise SourceIdentityChanged(f"unlink source identity changed: {leaf}")
    final = os.stat(leaf, dir_fd=directory_fd, follow_symlinks=False)
    if (
        not stat.S_ISREG(final.st_mode)
        or final.st_nlink != 1
        or (hasattr(os, "getuid") and final.st_uid != os.getuid())
        or (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns)
        != (expected.dev, expected.ino, expected.size, expected.mtime_ns)
    ):
        raise SourceIdentityChanged(f"unlink pathname identity changed: {leaf}")
    os.unlink(leaf, dir_fd=directory_fd)
    os.fsync(directory_fd)


def evidence_dict(prefix: str, evidence: FileEvidence):
    return {f"{prefix}_{key}": value for key, value in asdict(evidence).items()}
