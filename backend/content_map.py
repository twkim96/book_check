"""Whole-body content maps: a rebuildable, content-addressed chunk cache.

A map is the ordered list of content-defined chunks of one file's normalized
body (TXT: strict decode -> NFC -> whitespace removed, the same stream as the
fingerprint's ``normalized_sha256``; EPUB: spine-order visible text with the
same normalization). Each chunk is kept as a 64-bit hash and its length in
normalized code points. Chunks end after a sentence-ending character whose
preceding window hashes into the boundary class, so an insertion or deletion
only changes the chunks around it, and TXT and EPUB copies of the same body
produce the same chunks.

Maps answer "which files share body text, how much, in what order, and where
the gaps are" without reading files again. They are candidate and
classification evidence only: automatic disposal still needs the existing
ordered-body proof, which re-reads the files.

The cache lives outside the state DB (``project_paths.CONTENT_MAP_DB``), keyed
by raw SHA and map version, so it stays valid across moves and renames and can
be deleted and rebuilt at the cost of reading the files again. It is never
evidence: nothing in the state DB refers to it.
"""

from __future__ import annotations

import argparse
import bisect
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import struct
import sys
import time
import uuid
import zlib
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

CONTENT_MAP_VERSION = "content-map-1"
MAP_VERSION = 1
CACHE_SCHEMA_VERSION = 1

# Chunking parameters are part of MAP_VERSION: changing any of them needs a
# new version (and a new full read).
BOUNDARY_WINDOW = 32
BOUNDARY_DIVISOR = 24
MIN_CHUNK_CHARS = 128
MAX_CHUNK_CHARS = 4096
SENTENCE_END = re.compile("[.!?。…」』”]")
# Postings keep one chunk in eight (by hash), enough shared samples for any
# body long enough to matter while keeping the index small.
POSTING_SAMPLE_MASK = 7
_PACK = struct.Struct("<qI")

TXT_STATUSES = frozenset({"ok"})
EPUB_STATUSES = frozenset({"epub_content"})


class ContentMapError(Exception):
    pass


def _chunk_hash(text: str) -> int:
    digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "little", signed=True)


def _is_boundary(window: str) -> bool:
    digest = hashlib.blake2b(window.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "little") % BOUNDARY_DIVISOR == 0


class Chunker:
    """Streaming content-defined chunker; the result is independent of how the
    normalized text is split across ``feed`` calls."""

    def __init__(self):
        self._buffer = ""       # unconsumed text; the current chunk starts at _start
        self._start = 0
        self._context = ""      # up to BOUNDARY_WINDOW chars before the chunk start
        self._scanned = 0       # buffer index up to which boundaries were checked
        self.chunks: list[tuple[int, int]] = []
        self.length = 0
        self._sha = hashlib.sha256()

    def _emit_to(self, cut: int):
        piece = self._buffer[self._start:cut]
        self.chunks.append((_chunk_hash(piece), len(piece)))
        self._context = (self._context + piece[-BOUNDARY_WINDOW:])[-BOUNDARY_WINDOW:]
        self._start = cut
        self._scanned = cut

    def feed(self, text: str):
        if not text:
            return
        self.length += len(text)
        self._sha.update(text.encode("utf-8"))
        # Compact once per feed, never per chunk (a feed can be ~1M chars).
        self._buffer = self._buffer[self._start:] + text
        self._scanned -= self._start
        self._start = 0
        while True:
            cut = self._next_cut()
            if cut is None:
                break
            self._emit_to(cut)

    def _next_cut(self):
        buffer, start = self._buffer, self._start
        scan_from = max(self._scanned, start + MIN_CHUNK_CHARS - 1)
        limit = min(len(buffer), start + MAX_CHUNK_CHARS)
        for match in SENTENCE_END.finditer(buffer, scan_from, limit):
            cut = match.end()
            window_start = cut - BOUNDARY_WINDOW
            if window_start >= start:
                window = buffer[window_start:cut]
            else:
                window = self._context[-(start - window_start):] + buffer[start:cut]
            if _is_boundary(window):
                return cut
        if len(buffer) - start >= MAX_CHUNK_CHARS:
            return start + MAX_CHUNK_CHARS
        self._scanned = max(scan_from, limit)
        return None

    def finish(self):
        if self._start < len(self._buffer):
            self._emit_to(len(self._buffer))
        self._buffer, self._start, self._scanned = "", 0, 0
        return self.chunks

    @property
    def normalized_sha256(self) -> str:
        return self._sha.hexdigest()


def pack_chunks(chunks) -> bytes:
    return zlib.compress(b"".join(_PACK.pack(h, n) for h, n in chunks), 6)


def unpack_chunks(blob: bytes):
    raw = zlib.decompress(blob)
    if len(raw) % _PACK.size:
        raise ContentMapError("corrupt chunk blob")
    return [_PACK.unpack_from(raw, offset) for offset in range(0, len(raw), _PACK.size)]


# --------------------------------------------------------------------------
# Building one map


@dataclass(frozen=True)
class BuiltMap:
    raw_sha256: str
    kind: str
    encoding: str | None
    normalized_sha256: str
    normalized_length: int
    chunks: tuple
    read_bytes: int
    identity: tuple | None = None   # (dev, ino, size, mtime_ns) the bytes were read under


def _identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def build_txt_map(path, *, encoding, expected_raw_sha256=None,
                  expected_normalized_sha256=None) -> BuiltMap:
    from text_preview import normalized_text_fingerprint

    before = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise ContentMapError("not a regular file")
    chunker = Chunker()
    result = normalized_text_fingerprint(path, encoding, text_sink=chunker.feed)
    chunks = chunker.finish()
    after = os.stat(path, follow_symlinks=False)
    if _identity(before) != _identity(after):
        raise ContentMapError("source changed during read")
    if expected_raw_sha256 and result["raw_sha256"] != expected_raw_sha256:
        raise ContentMapError("raw sha differs from fingerprint")
    if result["normalized_sha256"] != chunker.normalized_sha256:
        raise ContentMapError("chunk stream differs from normalized stream")
    if expected_normalized_sha256 and result["normalized_sha256"] != expected_normalized_sha256:
        raise ContentMapError("normalized sha differs from fingerprint")
    return BuiltMap(result["raw_sha256"], "txt", encoding, result["normalized_sha256"],
                    result["normalized_length"], tuple(chunks), result["read_bytes"],
                    _identity(after))


def build_epub_map(path, *, expected_raw_sha256=None) -> BuiltMap:
    from mutation_io import inspect_epub_spine_text

    chunker = Chunker()
    evidence = inspect_epub_spine_text(path, text_sink=chunker.feed)
    chunks = chunker.finish()
    raw_sha = evidence.file_evidence.sha256
    if expected_raw_sha256 and raw_sha != expected_raw_sha256:
        raise ContentMapError("raw sha differs from fingerprint")
    file_evidence = evidence.file_evidence
    return BuiltMap(raw_sha, "epub", None, chunker.normalized_sha256, chunker.length,
                    tuple(chunks), file_evidence.size,
                    (file_evidence.dev, file_evidence.ino, file_evidence.size, file_evidence.mtime_ns))


def _build_one(task):
    """Worker entry: build one map or describe why it failed."""
    try:
        if task["kind"] == "txt":
            built = build_txt_map(
                task["path"], encoding=task["encoding"],
                expected_raw_sha256=task.get("raw_sha256"),
                expected_normalized_sha256=task.get("normalized_sha256"))
        else:
            built = build_epub_map(task["path"], expected_raw_sha256=task.get("raw_sha256"))
        return {"task": task, "map": built}
    except (ContentMapError, OSError, UnicodeDecodeError, RuntimeError, ValueError) as exc:
        return {"task": task, "error": type(exc).__name__, "detail": str(exc)[:300]}
    except Exception as exc:  # zip/xml parser errors from damaged EPUBs
        return {"task": task, "error": type(exc).__name__, "detail": str(exc)[:300]}


# --------------------------------------------------------------------------
# Cache storage

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS maps (
    map_id INTEGER PRIMARY KEY,
    raw_sha256 TEXT NOT NULL,
    map_version INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('txt', 'epub')),
    encoding TEXT,
    normalized_sha256 TEXT NOT NULL,
    normalized_length INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    chunks BLOB NOT NULL,
    chunks_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (raw_sha256, map_version)
);
CREATE TABLE IF NOT EXISTS postings (
    chunk_hash INTEGER NOT NULL,
    map_id INTEGER NOT NULL REFERENCES maps(map_id),
    position INTEGER NOT NULL,
    PRIMARY KEY (chunk_hash, map_id, position)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS postings_by_map ON postings(map_id);
CREATE TABLE IF NOT EXISTS failures (
    raw_sha256 TEXT NOT NULL,
    map_version INTEGER NOT NULL,
    reason TEXT NOT NULL,
    detail TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    last_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (raw_sha256, map_version)
);
-- Files without a recorded fingerprint are keyed by their stat identity so a
-- resumed backfill does not read them again (no paths are stored).
CREATE TABLE IF NOT EXISTS file_identities (
    dev INTEGER NOT NULL,
    ino INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    raw_sha256 TEXT NOT NULL,
    PRIMARY KEY (dev, ino, size, mtime_ns)
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    map_version INTEGER NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    scope_json TEXT NOT NULL,
    stats_json TEXT
);
"""


def connect_cache(path, *, create=True) -> sqlite3.Connection:
    path = Path(path)
    if not create and not path.exists():
        raise ContentMapError(f"content map cache does not exist: {path}")
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if create:
        conn.executescript(_SCHEMA)
        current = conn.execute("SELECT value FROM meta WHERE key = 'cache_schema'").fetchone()
        if current is None:
            conn.execute("INSERT INTO meta(key, value) VALUES ('cache_schema', ?)",
                         (str(CACHE_SCHEMA_VERSION),))
            conn.commit()
        elif int(current[0]) != CACHE_SCHEMA_VERSION:
            raise ContentMapError(f"unsupported content map cache schema {current[0]}")
    return conn


def store_map(conn, built: BuiltMap) -> int:
    """Insert one map and its sampled postings; an existing map is kept."""
    blob = pack_chunks(built.chunks)
    cursor = conn.execute(
        "INSERT OR IGNORE INTO maps(raw_sha256, map_version, kind, encoding, normalized_sha256, "
        "normalized_length, chunk_count, chunks, chunks_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (built.raw_sha256, MAP_VERSION, built.kind, built.encoding, built.normalized_sha256,
         built.normalized_length, len(built.chunks), blob, hashlib.sha256(blob).hexdigest()),
    )
    if cursor.rowcount == 0:
        return conn.execute("SELECT map_id FROM maps WHERE raw_sha256 = ? AND map_version = ?",
                            (built.raw_sha256, MAP_VERSION)).fetchone()[0]
    map_id = cursor.lastrowid
    conn.executemany(
        "INSERT OR IGNORE INTO postings(chunk_hash, map_id, position) VALUES (?, ?, ?)",
        [(h, map_id, i) for i, (h, _n) in enumerate(built.chunks) if (h & POSTING_SAMPLE_MASK) == 0],
    )
    conn.execute("DELETE FROM failures WHERE raw_sha256 = ? AND map_version = ?",
                 (built.raw_sha256, MAP_VERSION))
    return map_id


def record_failure(conn, raw_sha256, reason, detail=None):
    conn.execute(
        "INSERT INTO failures(raw_sha256, map_version, reason, detail) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(raw_sha256, map_version) DO UPDATE SET reason = excluded.reason, "
        "detail = excluded.detail, attempts = attempts + 1, last_at = CURRENT_TIMESTAMP",
        (raw_sha256, MAP_VERSION, reason, detail),
    )


def load_map(conn, raw_sha256):
    row = conn.execute(
        "SELECT * FROM maps WHERE raw_sha256 = ? AND map_version = ?", (raw_sha256, MAP_VERSION)
    ).fetchone()
    if row is None:
        return None
    blob = row["chunks"]
    if hashlib.sha256(blob).hexdigest() != row["chunks_sha256"]:
        raise ContentMapError(f"content map blob checksum mismatch: {raw_sha256}")
    chunks = unpack_chunks(blob)
    if len(chunks) != row["chunk_count"] or sum(n for _h, n in chunks) != row["normalized_length"]:
        raise ContentMapError(f"content map shape mismatch: {raw_sha256}")
    return {"map_id": row["map_id"], "raw_sha256": raw_sha256, "kind": row["kind"],
            "normalized_sha256": row["normalized_sha256"],
            "normalized_length": row["normalized_length"], "chunks": chunks}


# --------------------------------------------------------------------------
# Comparing maps (no file reads)


def _longest_increasing(positions):
    """Indices of a longest strictly increasing subsequence of ``positions``."""
    tails, tails_index, previous = [], [], [None] * len(positions)
    for index, value in enumerate(positions):
        slot = bisect.bisect_left(tails, value)
        if slot == len(tails):
            tails.append(value)
            tails_index.append(index)
        else:
            tails[slot] = value
            tails_index[slot] = index
        previous[index] = tails_index[slot - 1] if slot else None
    result, cursor = [], tails_index[-1] if tails_index else None
    while cursor is not None:
        result.append(cursor)
        cursor = previous[cursor]
    return result[::-1]


def compare_maps(source, target, *, min_gap_chars=2000):
    """Ordered coverage of ``source`` by ``target`` and the uncovered runs.

    Each source chunk is matched to the first unused target chunk with the same
    hash; the longest in-order chain of matches counts as covered. Gaps are
    maximal runs of uncovered source chunks, in normalized source offsets.
    """
    occurrences = {}
    for position, (chunk_hash, _length) in enumerate(target["chunks"]):
        occurrences.setdefault(chunk_hash, []).append(position)
    used = {}
    matched_source, matched_target = [], []
    for index, (chunk_hash, _length) in enumerate(source["chunks"]):
        slots = occurrences.get(chunk_hash)
        if not slots:
            continue
        cursor = used.get(chunk_hash, 0)
        if cursor >= len(slots):
            continue
        used[chunk_hash] = cursor + 1
        matched_source.append(index)
        matched_target.append(slots[cursor])
    chain = _longest_increasing(matched_target)
    covered = {matched_source[i] for i in chain}
    total = source["normalized_length"] or 0
    covered_chars = 0
    gaps, offset, gap_start, gap_chars = [], 0, None, 0
    for index, (_hash, length) in enumerate(source["chunks"]):
        if index in covered:
            covered_chars += length
            if gap_start is not None:
                gaps.append((gap_start, gap_chars))
                gap_start, gap_chars = None, 0
        else:
            if gap_start is None:
                gap_start = offset
            gap_chars += length
        offset += length
    if gap_start is not None:
        gaps.append((gap_start, gap_chars))
    significant = [g for g in gaps if g[1] >= min_gap_chars]
    return {
        "source_chars": total,
        "covered_chars": covered_chars,
        "coverage_ppm": (covered_chars * 1_000_000 // total) if total else 0,
        "unordered_matches": len(matched_source),
        "gap_count": len(significant),
        "gap_chars": sum(g[1] for g in significant),
        "inner_gap_chars": sum(g[1] for g in significant
                               if g[0] > 0 and g[0] + g[1] < total),
        "gaps": significant[:64],
    }


def compare_pair(left, right, *, min_gap_chars=2000):
    forward = compare_maps(left, right, min_gap_chars=min_gap_chars)
    reverse = compare_maps(right, left, min_gap_chars=min_gap_chars)
    return {
        "left_raw_sha256": left["raw_sha256"],
        "right_raw_sha256": right["raw_sha256"],
        "normalized_equal": left["normalized_sha256"] == right["normalized_sha256"],
        "forward": forward,
        "reverse": reverse,
        # Each side has substantial body the other lacks: a merge candidate
        # to examine, not a merge decision.
        "complementary": forward["gap_chars"] >= min_gap_chars and reverse["gap_chars"] >= min_gap_chars,
    }


def recall_pairs(conn, *, max_document_frequency=16, min_shared=3, map_ids=None):
    """Map pairs sharing at least ``min_shared`` sampled chunks.

    A chunk found in more than ``max_document_frequency`` maps is common text
    (notices, boilerplate) and does not count. ``map_ids`` limits one side to
    those maps (incremental recall); the other side is the whole cache.
    """
    rows = conn.execute(
        "SELECT p.chunk_hash, p.map_id FROM postings p JOIN maps m ON m.map_id = p.map_id "
        "WHERE m.map_version = ? ORDER BY p.chunk_hash", (MAP_VERSION,)
    )
    shared = {}
    common = 0
    group_hash, group = None, set()

    def flush():
        nonlocal common
        if len(group) < 2:
            return
        if len(group) > max_document_frequency:
            common += 1
            return
        members = sorted(group)
        for i, left in enumerate(members):
            for right in members[i + 1:]:
                if map_ids is not None and left not in map_ids and right not in map_ids:
                    continue
                shared[(left, right)] = shared.get((left, right), 0) + 1

    for chunk_hash, map_id in rows:
        if chunk_hash != group_hash:
            flush()
            group_hash, group = chunk_hash, set()
        group.add(map_id)
    flush()
    pairs = sorted((pair, count) for pair, count in shared.items() if count >= min_shared)
    return pairs, {"common_chunks": common, "pairs": len(pairs)}


# --------------------------------------------------------------------------
# Backfill


def _targets(state_db, *, include_paths=None):
    """Active house TXT/EPUB files with their recorded fingerprint, one per raw SHA."""
    conn = sqlite3.connect(f"file:{Path(state_db)}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(
            "SELECT x.file_id, x.canonical_path, f.raw_sha256, f.normalized_sha256, f.encoding, f.status "
            "FROM files x LEFT JOIN fingerprints f ON f.fingerprint_id = x.current_fingerprint_id "
            "WHERE x.active = 1 AND x.source = 'house' ORDER BY x.canonical_path"
        ).fetchall()
    finally:
        conn.close()
    tasks, skipped = {}, {}
    for row in rows:
        path = row["canonical_path"]
        if include_paths is not None and path not in include_paths:
            continue
        suffix = Path(path).suffix.casefold()
        status = row["status"]
        if suffix == ".txt" and (status is None or status in TXT_STATUSES):
            kind = "txt"
        elif suffix == ".epub" and (status is None or status in EPUB_STATUSES):
            kind = "epub"
        else:
            reason = f"unsupported:{suffix or 'none'}:{status or 'no_fingerprint'}"
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        key = row["raw_sha256"] or f"path:{path}"
        if key in tasks:
            continue
        tasks[key] = {"kind": kind, "path": path, "file_id": row["file_id"],
                      "raw_sha256": row["raw_sha256"], "encoding": row["encoding"],
                      "normalized_sha256": row["normalized_sha256"] if kind == "txt" else None}
    return list(tasks.values()), skipped


def _prepare_task(task):
    """Fill the encoding of a TXT without a fingerprint (one validation read)."""
    if task["kind"] == "txt" and not task.get("encoding"):
        from text_preview import detect_text_encoding

        encoding, error = detect_text_encoding(task["path"])
        if encoding is None:
            raise ContentMapError(f"no strict encoding: {error}")
        task = {**task, "encoding": encoding}
    return task


def _build_task(task):
    try:
        task = _prepare_task(task)
    except (ContentMapError, OSError) as exc:
        return {"task": task, "error": type(exc).__name__, "detail": str(exc)[:300]}
    return _build_one(task)


def _resolve_unkeyed(conn, task):
    """Give a file without a recorded fingerprint the raw SHA a previous run
    computed for the same stat identity (no read)."""
    if task["raw_sha256"]:
        return task
    try:
        identity = _identity(os.stat(task["path"], follow_symlinks=False))
    except OSError:
        return task
    known = conn.execute(
        "SELECT raw_sha256 FROM file_identities WHERE dev = ? AND ino = ? AND size = ? "
        "AND mtime_ns = ?", identity).fetchone()
    return {**task, "identity": identity, "raw_sha256": known[0] if known else None}


class _CacheLock:
    def __init__(self, cache_path):
        self.path = Path(str(cache_path) + ".lock")
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.fd)
            raise ContentMapError("another content map backfill is running")
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def backfill(state_db, cache_path, *, workers=1, limit=None, retry_failed=False,
             include_paths=None, max_read_bytes=None, progress=None, commit_every=50):
    """Build missing maps for active house files; resumable and read-only on the state DB."""
    tasks, skipped = _targets(state_db, include_paths=include_paths)
    with _CacheLock(cache_path):
        conn = connect_cache(cache_path)
        try:
            have = {r[0] for r in conn.execute(
                "SELECT raw_sha256 FROM maps WHERE map_version = ?", (MAP_VERSION,))}
            failed = {r[0] for r in conn.execute(
                "SELECT raw_sha256 FROM failures WHERE map_version = ?", (MAP_VERSION,))}
            stats = {"targets": len(tasks), "skipped_unsupported": skipped,
                     "already_mapped": 0, "previously_failed": 0, "built": 0,
                     "failed": {}, "read_bytes": 0, "stopped": None}
            pending = []
            for task in tasks:
                task = _resolve_unkeyed(conn, task)
                sha = task["raw_sha256"]
                if sha and sha in have:
                    stats["already_mapped"] += 1
                elif sha and sha in failed and not retry_failed:
                    stats["previously_failed"] += 1
                else:
                    pending.append(task)
            if limit is not None:
                pending = pending[:limit]
            stats["attempted"] = len(pending)
            run_id = f"content-map-{uuid.uuid4().hex}"
            conn.execute("INSERT INTO runs(run_id, map_version, scope_json) VALUES (?, ?, ?)",
                         (run_id, MAP_VERSION, json.dumps({
                             "state_db": str(state_db), "limit": limit, "workers": workers,
                             "retry_failed": retry_failed,
                             "include_paths": len(include_paths) if include_paths is not None else None,
                         })))
            conn.commit()

            def handle(outcome, done):
                task = outcome["task"]
                if "map" in outcome:
                    built = outcome["map"]
                    store_map(conn, built)
                    if (task.get("identity") and not task.get("raw_sha256")
                            and built.identity == task["identity"]):
                        conn.execute("INSERT OR REPLACE INTO file_identities(dev, ino, size, mtime_ns, "
                                     "raw_sha256) VALUES (?, ?, ?, ?, ?)",
                                     (*task["identity"], built.raw_sha256))
                    stats["built"] += 1
                    stats["read_bytes"] += built.read_bytes
                else:
                    key = task.get("raw_sha256")
                    reason = outcome["error"]
                    stats["failed"][reason] = stats["failed"].get(reason, 0) + 1
                    if key:
                        record_failure(conn, key, reason, outcome.get("detail"))
                if done % commit_every == 0:
                    conn.commit()
                if progress:
                    progress(done, len(pending), stats)

            started = time.monotonic()
            done = 0
            if workers <= 1:
                for task in pending:
                    done += 1
                    handle(_build_task(task), done)
                    if max_read_bytes is not None and stats["read_bytes"] >= max_read_bytes:
                        stats["stopped"] = "max_read_bytes"
                        break
            else:
                with ProcessPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(_build_task, task) for task in pending]
                    try:
                        for future in as_completed(futures):
                            done += 1
                            handle(future.result(), done)
                            if max_read_bytes is not None and stats["read_bytes"] >= max_read_bytes:
                                stats["stopped"] = "max_read_bytes"
                                for other in futures:
                                    other.cancel()
                                break
                    except BaseException:
                        for other in futures:
                            other.cancel()
                        raise
            stats["seconds"] = round(time.monotonic() - started, 1)
            stats["remaining"] = len(pending) - done
            conn.execute("UPDATE runs SET finished_at = CURRENT_TIMESTAMP, stats_json = ? WHERE run_id = ?",
                         (json.dumps(stats, sort_keys=True), run_id))
            conn.commit()
            stats["run_id"] = run_id
            return stats
        finally:
            conn.close()


def coverage_report(state_db, cache_path):
    """How much of the active house the cache covers (no file reads)."""
    tasks, skipped = _targets(state_db)
    conn = connect_cache(cache_path)
    try:
        have = {r[0] for r in conn.execute(
            "SELECT raw_sha256 FROM maps WHERE map_version = ?", (MAP_VERSION,))}
        failures = {}
        for row in conn.execute("SELECT reason, COUNT(*) FROM failures WHERE map_version = ? "
                                "GROUP BY reason", (MAP_VERSION,)):
            failures[row[0]] = row[1]
        mapped = sum(1 for t in tasks if _resolve_unkeyed(conn, t)["raw_sha256"] in have)
        return {"map_version": MAP_VERSION, "targets": len(tasks), "mapped": mapped,
                "unmapped": len(tasks) - mapped, "failures": failures,
                "skipped_unsupported": skipped,
                "cache_maps": conn.execute("SELECT COUNT(*) FROM maps").fetchone()[0],
                "cache_postings": conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0]}
    finally:
        conn.close()


def main(argv=None):
    from project_paths import CONTENT_MAP_DB, STATE_DB

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--state-db", default=str(STATE_DB))
    parser.add_argument("--cache", default=str(CONTENT_MAP_DB))
    sub = parser.add_subparsers(dest="command", required=True)
    fill = sub.add_parser("backfill", help="build missing maps (reads files; never writes the state DB)")
    fill.add_argument("--workers", type=int, default=1)
    fill.add_argument("--limit", type=int)
    fill.add_argument("--retry-failed", action="store_true")
    fill.add_argument("--max-read-bytes", type=int)
    fill.add_argument("--paths-file", help="only these canonical paths (one per line; rehearsal sample)")
    sub.add_parser("coverage", help="report cache coverage of the active house (no file reads)")
    args = parser.parse_args(argv)
    if args.command == "coverage":
        print(json.dumps(coverage_report(args.state_db, args.cache), indent=2, sort_keys=True))
        return 0
    include = None
    if args.paths_file:
        include = {line.rstrip("\n") for line in Path(args.paths_file).read_text(encoding="utf-8").splitlines()
                   if line.strip()}

    def progress(done, total, stats):
        if done % 200 == 0 or done == total:
            print(f"{done}/{total} built={stats['built']} failed={sum(stats['failed'].values())} "
                  f"read={stats['read_bytes'] / 1e9:.1f}GB", file=sys.stderr, flush=True)

    stats = backfill(args.state_db, args.cache, workers=args.workers, limit=args.limit,
                     retry_failed=args.retry_failed, include_paths=include,
                     max_read_bytes=args.max_read_bytes, progress=progress)
    print(json.dumps(stats, indent=2, sort_keys=True))
    return 0 if not stats["failed"] and not stats["stopped"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
