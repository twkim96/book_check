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
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

CONTENT_MAP_VERSION = "content-map-2"
MAP_VERSION = 2
CACHE_SCHEMA_VERSION = 2

# Chunking parameters are part of MAP_VERSION: changing any of them needs a
# new version (and a new full read).
BOUNDARY_WINDOW = 32
BOUNDARY_DIVISOR = 24
MIN_CHUNK_CHARS = 128
MAX_CHUNK_CHARS = 4096
SENTENCE_END = re.compile("[.!?。…」』”]")
# Text without sentence ends still needs content-defined cuts, or one early
# insertion would shift every later forced cut. About one character in 13
# (by code point) is a fallback candidate; its window hash picks 1 in 32.
FALLBACK_DIVISOR = 32
FALLBACK_MARK = re.compile("[" + "".join(re.escape(chr(code))
    for lo, hi in ((0x21, 0x7F), (0xAC00, 0xD7A4), (0x3400, 0xA000))
    for code in range(lo, hi) if code % 13 == 0) + "]")
# Postings index every distinct chunk of every map: a short volume fully
# inside a long combined edition must share all of its chunks with it (a
# sample would miss it). The index is rebuilt from stored chunks (``reindex``)
# without reading files when this policy changes.
INDEX_POLICY = "all-distinct-chunks"
_PACK = struct.Struct("<qI")
# Line-exact positions kept for later reading without a full re-read.
ANCHOR_EVERY_CHARS = 4096
_ANCHOR = struct.Struct("<QQI")          # normalized offset, raw byte offset, line number
LINE_ENCODINGS = frozenset({"utf-8", "utf-8-sig", "cp949"})   # b"\n" never inside a char
# This pattern and the length gate are part of the content-map-2 profile.
_MAP_CHAPTER = re.compile(r"^(?:[#<〈]*(?:EP[.]?|제)?\d+(?:화|회|장|권|[.>〉-])|외전\d+화)", re.I)


def _profile_id(prefix, value):
    return prefix + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def _content_profile():
    return {
        # Everything a stored map was read under: changing any of it means the
        # files must be read again (bump MAP_VERSION).
        "map_version": MAP_VERSION,
        "normalization": "strict-decode NFC whitespace-free (fingerprint normalized_sha256 stream)",
        "lines": "split on LF and on CR not followed by LF",
        "chunk": {"window": BOUNDARY_WINDOW, "divisor": BOUNDARY_DIVISOR, "min": MIN_CHUNK_CHARS,
                  "max": MAX_CHUNK_CHARS, "sentence_end": SENTENCE_END.pattern,
                  "fallback_divisor": FALLBACK_DIVISOR,
                  "fallback_mark_sha256": hashlib.sha256(FALLBACK_MARK.pattern.encode()).hexdigest()},
        "anchors": {"every_chars": ANCHOR_EVERY_CHARS, "chapter_pattern": _MAP_CHAPTER.pattern},
        "epub": "spine visible text; metadata; manifest/spine/member crc32; asset references; spine titles",
    }


# Stored with every map; the index profile is the cache's (meta) and changes
# only the postings, which ``reindex`` rebuilds from stored chunks.
CONTENT_PROFILE = _content_profile()
CONTENT_PROFILE_ID = _profile_id("cmp-", CONTENT_PROFILE)
INDEX_PROFILE = {"policy": INDEX_POLICY}
INDEX_PROFILE_ID = _profile_id("idx-", INDEX_PROFILE)
PROFILE_ID = CONTENT_PROFILE_ID
_CR_SPLIT = re.compile(rb"(?<=\r)(?!\n)")



class ContentMapError(Exception):
    pass


def _chunk_hash(text: str) -> int:
    digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "little", signed=True)


def _is_boundary(window: str, divisor: int = BOUNDARY_DIVISOR) -> bool:
    digest = hashlib.blake2b(window.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "little") % divisor == 0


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
            # No sentence boundary in a whole chunk: fall back to other
            # content-defined positions so later cuts resynchronize.
            for match in FALLBACK_MARK.finditer(buffer, start + MIN_CHUNK_CHARS - 1, limit):
                cut = match.end()
                window_start = cut - BOUNDARY_WINDOW
                window = (buffer[window_start:cut] if window_start >= start
                          else self._context[-(start - window_start):] + buffer[start:cut])
                if _is_boundary(window, FALLBACK_DIVISOR):
                    return cut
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
    features: dict | None = None    # anchors, chapter marks, EPUB structure (see load_map)


def _identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


class _Batcher:
    """Feed the chunker in large pieces (per-line feeds would recopy its buffer)."""

    def __init__(self, chunker, size=1 << 16):
        self.chunker, self.size, self.parts, self.count = chunker, size, [], 0

    def add(self, text):
        self.parts.append(text)
        self.count += len(text)
        if self.count >= self.size:
            self.flush()

    def flush(self):
        if self.parts:
            self.chunker.feed("".join(self.parts))
            self.parts, self.count = [], 0


MAX_DAMAGE_POSITIONS = 200
_ESCAPED = re.compile("[\udc80-\udcff]")
_ESCAPED_UTF16 = re.compile("[\udc00-\udcff]")


def _txt_lines(path, encoding, chunker, *, lossless=False):
    """Line-exact read: raw SHA, chunks, anchors and chapter marks in one pass.

    In UTF-8 and CP949 a newline byte is never part of another character and
    NFC never composes across a newline, so per-line strict decode, NFC and
    whitespace removal yield exactly the fingerprint's normalized stream (the
    caller still checks the normalized SHA against the fingerprint).

    ``lossless`` reads a lightly damaged text the way its fingerprint did
    (``lossless_legacy_text``: undecodable bytes kept as escape code points).
    The chunks see each damaged byte as U+FFFD and its normalized position is
    recorded; the escape-preserving stream is hashed in the fingerprint's own
    digest domain so the caller can match the fingerprint.
    """
    import unicodedata

    from text_preview import LOSSLESS_LEGACY_DIGEST_DOMAIN, _open_regular, strip_whitespace

    errors = "surrogateescape" if lossless else "strict"
    lossless_hasher = hashlib.sha256(LOSSLESS_LEGACY_DIGEST_DOMAIN) if lossless else None
    damage = {"count": 0, "positions": []}

    raw_hasher = hashlib.sha256()
    batch = _Batcher(chunker)
    anchors, chapters = [], []
    raw_offset = norm_offset = 0
    next_anchor = 0
    first = True
    line_no = 0

    def lines(stream):
        # LF lines, and within them CR-only line ends (old Mac text): a CR
        # byte is never part of another character in these encodings.
        for physical in stream:
            raw_hasher.update(physical)
            if b"\r" in physical[:-2] or (physical.endswith(b"\r")):
                yield from (part for part in _CR_SPLIT.split(physical) if part)
            else:
                yield physical

    with _open_regular(path) as stream:
        for raw_line in lines(stream):
            line_no += 1
            try:
                text = raw_line.decode(encoding, errors=errors) if (first or encoding != "utf-8-sig") \
                    else raw_line.decode("utf-8", errors=errors)
            except UnicodeDecodeError as exc:
                raise ContentMapError(
                    f"decode_error:{encoding}:line {line_no}:byte {raw_offset + exc.start}") from exc
            if first:
                text = text.lstrip("\ufeff")
                first = False
            token = strip_whitespace(unicodedata.normalize("NFC", text))
            if lossless and token:
                lossless_hasher.update(token.encode("utf-8", errors="surrogatepass"))
                for found in _ESCAPED.finditer(token):
                    damage["count"] += 1
                    if len(damage["positions"]) < MAX_DAMAGE_POSITIONS:
                        damage["positions"].append([norm_offset + found.start(), line_no])
                token = _ESCAPED.sub("\ufffd", token)
            if token:
                if norm_offset >= next_anchor:
                    anchors.append((norm_offset, raw_offset, line_no))
                    next_anchor = norm_offset + ANCHOR_EVERY_CHARS
                if len(token) <= 160 and _MAP_CHAPTER.match(token):
                    title = text.strip()[:80]
                    chapters.append([norm_offset, raw_offset, line_no,
                                     _ESCAPED.sub("\ufffd", title) if lossless else title])
                batch.add(token)
                norm_offset += len(token)
            raw_offset += len(raw_line)
    batch.flush()
    if lossless:
        return raw_hasher.hexdigest(), raw_offset, anchors, chapters, lossless_hasher.hexdigest(), damage
    return raw_hasher.hexdigest(), raw_offset, anchors, chapters


def _lossless_utf16(path, codec, chunker):
    """A lossless UTF-16 text (odd trailing byte): bounded in-memory read, no anchors."""
    import unicodedata

    from text_preview import lossless_legacy_text_fingerprint, strip_whitespace

    result = lossless_legacy_text_fingerprint(path)
    if result is None or result["encoding"] != codec:
        raise ContentMapError(f"lossless_unreadable:{codec}")
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != result["raw_sha256"]:
        raise ContentMapError("source changed during read")
    payload = raw[2:]
    trailing = payload[-1:] if len(payload) % 2 else b""
    text = (payload[:-1] if trailing else payload).decode(codec, errors="strict")
    if trailing:
        text += chr(0xDC00 + trailing[0])
    text = strip_whitespace(unicodedata.normalize("NFC", text).lstrip("\ufeff"))
    # The odd trailing byte is kept as U+DC00 + byte (any byte value).
    damage = {"count": len(_ESCAPED_UTF16.findall(text)),
              "positions": [[m.start(), None] for m in _ESCAPED_UTF16.finditer(text)][:MAX_DAMAGE_POSITIONS]}
    chunker.feed(_ESCAPED_UTF16.sub("\ufffd", text))
    return result["raw_sha256"], len(raw), result["normalized_sha256"], damage


def build_txt_map(path, *, encoding, expected_raw_sha256=None,
                  expected_normalized_sha256=None) -> BuiltMap:
    before = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise ContentMapError("not a regular file")
    chunker = Chunker()
    features = {"profile": CONTENT_PROFILE_ID}
    lossless_sha = None
    if encoding.startswith("lossless:"):
        # A lightly damaged text, read as its fingerprint read it.
        codec = encoding.split(":", 1)[1]
        if codec in LINE_ENCODINGS:
            raw_sha, read_bytes, anchors, chapters, lossless_sha, damage = _txt_lines(
                path, codec, chunker, lossless=True)
            features.update(anchors=b"".join(_ANCHOR.pack(*a) for a in anchors), chapters=chapters)
        elif codec in ("utf-16-le", "utf-16-be"):
            raw_sha, read_bytes, lossless_sha, damage = _lossless_utf16(path, codec, chunker)
            features.update(anchors=b"", chapters=[], anchors_unsupported=codec)
        else:
            raise ContentMapError(f"unsupported lossless encoding: {codec}")
        features["damage"] = damage
    elif encoding in LINE_ENCODINGS:
        raw_sha, read_bytes, anchors, chapters = _txt_lines(path, encoding, chunker)
        features.update(anchors=b"".join(_ANCHOR.pack(*a) for a in anchors), chapters=chapters)
    else:
        # UTF-16: a newline byte can sit inside a character; keep the stream
        # reader (no line anchors for these few files).
        from text_preview import normalized_text_fingerprint

        result = normalized_text_fingerprint(path, encoding, text_sink=chunker.feed)
        raw_sha, read_bytes = result["raw_sha256"], result["read_bytes"]
        features.update(anchors=b"", chapters=[], anchors_unsupported=encoding)
    chunks = chunker.finish()
    after = os.stat(path, follow_symlinks=False)
    if _identity(before) != _identity(after):
        raise ContentMapError("source changed during read")
    if expected_raw_sha256 and raw_sha != expected_raw_sha256:
        raise ContentMapError("raw sha differs from fingerprint")
    if expected_normalized_sha256 and (lossless_sha or chunker.normalized_sha256) != expected_normalized_sha256:
        raise ContentMapError("normalized sha differs from fingerprint")
    return BuiltMap(raw_sha, "txt", encoding, chunker.normalized_sha256, chunker.length,
                    tuple(chunks), read_bytes, _identity(after), features)


_ASSET_REF = re.compile(rb"<(?:img|image|link|source|video|audio)\b[^>]*?(?:src|href|xlink:href)\s*=\s*[\"']([^\"'#?]+)",
                        re.IGNORECASE)
_TITLE_TAG = re.compile(rb"<(?:title|h1|h2|h3)\b[^>]*>(.*?)</(?:title|h1|h2|h3)\s*>", re.IGNORECASE | re.DOTALL)
_TAGS = re.compile(r"<[^>]+>")


def _spine_markup_features(member, raw, members):
    """Asset references (and the missing ones) and the first heading of one spine document."""
    import posixpath
    from urllib.parse import unquote

    base = posixpath.dirname(member)
    assets, missing = [], []
    for match in _ASSET_REF.finditer(raw):
        ref = unquote(match.group(1).decode("utf-8", errors="replace")).strip()
        if not ref or "://" in ref or ref.startswith("data:"):
            continue
        target = posixpath.normpath(posixpath.join(base, ref))
        assets.append(target)
        if target not in members:
            missing.append(target)
    title = None
    found = _TITLE_TAG.search(raw)
    if found:
        title = " ".join(_TAGS.sub(" ", found.group(1).decode("utf-8", errors="replace")).split())[:80] or None
    return {"assets": sorted(set(assets)), "missing_assets": sorted(set(missing)), "title": title}


def build_epub_map(path, *, expected_raw_sha256=None) -> BuiltMap:
    from mutation_io import inspect_epub_spine_text

    chunker = Chunker()
    batch = _Batcher(chunker)
    spine_lengths, markups = [], []

    def sink(text):
        spine_lengths.append(len(text))
        batch.add(text)

    structure = {}
    # Tolerant: a broken package (a missing cover page, a repeated manifest
    # id) still maps; what was skipped is kept in ``problems`` for the reader.
    evidence = inspect_epub_spine_text(path, text_sink=sink, structure_sink=structure.update,
                                       markup_sink=lambda member, raw: markups.append((member, raw)),
                                       tolerant=True)
    batch.flush()
    chunks = chunker.finish()
    raw_sha = evidence.file_evidence.sha256
    if expected_raw_sha256 and raw_sha != expected_raw_sha256:
        raise ContentMapError("raw sha differs from fingerprint")
    members = set(structure.pop("members", []))
    offset, spine = 0, []
    for item, length, (member, raw) in zip(structure.get("spine", []), spine_lengths, markups):
        spine.append({**item, "normalized_range": [offset, offset + length],
                      **_spine_markup_features(member, raw, members)})
        offset += length
    features = {"profile": CONTENT_PROFILE_ID, "anchors": b"", "chapters": [],
                "epub": {**structure, "spine": spine, "identifiers": list(evidence.identifiers),
                         "metadata": {"titles": list(evidence.titles), "creators": list(evidence.creators),
                                      "publishers": list(evidence.publishers), "dates": list(evidence.dates)},
                         "missing_asset_count": sum(len(item["missing_assets"]) for item in spine),
                         "problem_count": len(structure.get("problems") or ()),
                         "text_sha256": evidence.text_sha256}}
    file_evidence = evidence.file_evidence
    return BuiltMap(raw_sha, "epub", None, chunker.normalized_sha256, chunker.length,
                    tuple(chunks), file_evidence.size,
                    (file_evidence.dev, file_evidence.ino, file_evidence.size, file_evidence.mtime_ns),
                    features)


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
    profile TEXT NOT NULL,
    -- zlib of packed (normalized offset, raw byte offset, line) anchors
    anchors BLOB NOT NULL,
    -- zlib JSON: chapter marks, EPUB manifest/spine/members, encoding notes
    features BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (raw_sha256, map_version)
);
CREATE TABLE IF NOT EXISTS postings (
    chunk_hash INTEGER NOT NULL,
    map_id INTEGER NOT NULL REFERENCES maps(map_id),
    PRIMARY KEY (chunk_hash, map_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS postings_by_map ON postings(map_id);
CREATE INDEX IF NOT EXISTS maps_by_normalized ON maps(normalized_sha256);
-- Covers the SHA/version/profile lookups without reading the row: the
-- profile column sits after the chunks BLOB, so filtering on it from the
-- table read every map's overflow pages (~2 GB for 20k maps).
CREATE INDEX IF NOT EXISTS maps_by_sha_profile ON maps(raw_sha256, map_version, profile);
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
    """Open the cache. ``create=False`` opens it read-only (never creates or
    changes it) and checks its schema version."""
    path = Path(path)
    if not create:
        from state_repository import sqlite_file_uri

        if not path.is_file():
            raise ContentMapError(f"content map cache does not exist: {path}")
        conn = sqlite3.connect(sqlite_file_uri(path.resolve(), "mode=ro"), uri=True, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        try:
            current = conn.execute("SELECT value FROM meta WHERE key = 'cache_schema'").fetchone()
        except sqlite3.Error as exc:
            conn.close()
            raise ContentMapError(f"unreadable content map cache: {exc}") from exc
        if current is None or int(current[0]) != CACHE_SCHEMA_VERSION:
            conn.close()
            raise ContentMapError(f"unsupported content map cache schema {current[0] if current else None}")
        return conn
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_SCHEMA)
    current = conn.execute("SELECT value FROM meta WHERE key = 'cache_schema'").fetchone()
    if current is None:
        conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)",
                         [("cache_schema", str(CACHE_SCHEMA_VERSION)), ("index_profile", INDEX_PROFILE_ID)])
        conn.commit()
    elif int(current[0]) != CACHE_SCHEMA_VERSION:
        raise ContentMapError(f"unsupported content map cache schema {current[0]}")
    return conn


def index_is_current(conn) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key = 'index_profile'").fetchone()
    return row is not None and row[0] == INDEX_PROFILE_ID


def reindex(cache_path):
    """Rebuild the postings from stored chunks under the current index profile
    (no file is read)."""
    conn = connect_cache(cache_path)
    try:
        conn.execute("DELETE FROM postings")
        count = 0
        for map_id, blob in conn.execute(
                "SELECT map_id, chunks FROM maps WHERE map_version = ?", (MAP_VERSION,)).fetchall():
            hashes = _posted_hashes(unpack_chunks(blob))
            conn.executemany("INSERT OR IGNORE INTO postings(chunk_hash, map_id) VALUES (?, ?)",
                             [(h, map_id) for h in sorted(hashes)])
            count += 1
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('index_profile', ?)", (INDEX_PROFILE_ID,))
        conn.commit()
        return {"maps": count, "postings": conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0],
                "index_profile": INDEX_PROFILE_ID}
    finally:
        conn.close()


def _posted_hashes(chunks):
    """Distinct posting hashes under the index policy (every distinct chunk)."""
    return {h for h, _n in chunks}


def store_map(conn, built: BuiltMap) -> int:
    """Insert one map and its postings; an existing map is kept."""
    blob = pack_chunks(built.chunks)
    features = dict(built.features or {})
    anchors = zlib.compress(features.pop("anchors", b"") or b"", 6)
    features_blob = zlib.compress(json.dumps(features, ensure_ascii=False, sort_keys=True).encode(), 6)
    cursor = conn.execute(
        "INSERT OR IGNORE INTO maps(raw_sha256, map_version, kind, encoding, normalized_sha256, "
        "normalized_length, chunk_count, chunks, chunks_sha256, profile, anchors, features) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (built.raw_sha256, MAP_VERSION, built.kind, built.encoding, built.normalized_sha256,
         built.normalized_length, len(built.chunks), blob, hashlib.sha256(blob).hexdigest(),
         features.get("profile", CONTENT_PROFILE_ID), anchors, features_blob),
    )
    if cursor.rowcount == 0:
        return conn.execute("SELECT map_id FROM maps WHERE raw_sha256 = ? AND map_version = ?",
                            (built.raw_sha256, MAP_VERSION)).fetchone()[0]
    map_id = cursor.lastrowid
    conn.executemany("INSERT OR IGNORE INTO postings(chunk_hash, map_id) VALUES (?, ?)",
                     [(h, map_id) for h in sorted(_posted_hashes(built.chunks))])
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
    if row is None or row["profile"] != CONTENT_PROFILE_ID:
        # A map read under another content profile is stale: read again.
        return None
    blob = row["chunks"]
    if hashlib.sha256(blob).hexdigest() != row["chunks_sha256"]:
        raise ContentMapError(f"content map blob checksum mismatch: {raw_sha256}")
    chunks = unpack_chunks(blob)
    if len(chunks) != row["chunk_count"] or sum(n for _h, n in chunks) != row["normalized_length"]:
        raise ContentMapError(f"content map shape mismatch: {raw_sha256}")
    return {"map_id": row["map_id"], "raw_sha256": raw_sha256, "kind": row["kind"],
            "encoding": row["encoding"], "normalized_sha256": row["normalized_sha256"],
            "normalized_length": row["normalized_length"], "chunks": chunks}


def load_features(conn, raw_sha256):
    """Anchors (normalized offset, raw byte offset, line) and the feature JSON."""
    row = conn.execute("SELECT anchors, features FROM maps WHERE raw_sha256 = ? AND map_version = ?",
                       (raw_sha256, MAP_VERSION)).fetchone()
    if row is None:
        return None
    raw = zlib.decompress(row["anchors"])
    anchors = [_ANCHOR.unpack_from(raw, i) for i in range(0, len(raw), _ANCHOR.size)]
    return {"anchors": anchors, **json.loads(zlib.decompress(row["features"]))}


# --------------------------------------------------------------------------
# Comparing maps (no file reads)


MAX_OCCURRENCES = 8   # target positions considered per repeated chunk


def _ordered_chain(source_chunks, target_chunks):
    """Source chunk indices on the heaviest in-order chain of equal chunks.

    Every (bounded) target occurrence of a chunk is a candidate, so a repeat
    near the start of the target cannot capture a chunk that belongs further
    on (a first-match rule would). Weight is the chunk length in characters.
    """
    occurrences = {}
    for position, (chunk_hash, _length) in enumerate(target_chunks):
        slots = occurrences.setdefault(chunk_hash, [])
        if len(slots) < MAX_OCCURRENCES:
            slots.append(position)
    size = len(target_chunks)
    tree_value, tree_node = [0] * (size + 1), [-1] * (size + 1)
    nodes = []   # (source index, previous node)

    def query(limit):   # best chain ending at a target position < limit
        best, node, i = 0, -1, limit
        while i > 0:
            if tree_value[i] > best:
                best, node = tree_value[i], tree_node[i]
            i -= i & -i
        return best, node

    def update(position, value, node):
        i = position + 1
        while i <= size:
            if value > tree_value[i]:
                tree_value[i], tree_node[i] = value, node
            i += i & -i

    best_total, best_node, matched = 0, -1, 0
    for index, (chunk_hash, length) in enumerate(source_chunks):
        slots = occurrences.get(chunk_hash)
        if not slots:
            continue
        matched += 1
        for position in reversed(slots):        # descending: one use per source chunk
            value, previous = query(position)
            value += length
            nodes.append((index, previous))
            update(position, value, len(nodes) - 1)
            if value > best_total:
                best_total, best_node = value, len(nodes) - 1
    chain = set()
    while best_node != -1:
        index, best_node = nodes[best_node]
        chain.add(index)
    return chain, matched


def compare_maps(source, target, *, min_gap_chars=2000):
    """Ordered coverage of ``source`` by ``target`` and the uncovered runs.

    The heaviest in-order chain of equal chunks (any bounded occurrence in the
    target) counts as covered. Gaps are maximal runs of uncovered source
    chunks, in normalized source offsets.
    """
    covered, matched = _ordered_chain(source["chunks"], target["chunks"])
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
        "unordered_matches": matched,
        "gap_count": len(significant),
        "gaps_truncated": len(significant) > 64,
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


def recall_pairs(conn, *, max_document_frequency=16, min_shared=3, active_map_ids=None,
                 delta_map_ids=None):
    """Map pairs sharing posted chunks; returns (pairs, stats).

    ``active_map_ids`` is the set document frequency is counted over (the
    active library); maps outside it are ignored entirely, so a history of
    retired copies never hides a current pair. A chunk in more than
    ``max_document_frequency`` active maps is common text and does not count.
    ``delta_map_ids`` limits one side to those maps (incremental recall) and
    reads only the postings of their chunks. A pair needs ``min_shared``
    shared chunks, or every posted chunk of its smaller side when that side
    posts fewer (short documents).
    """
    if not index_is_current(conn):
        raise ContentMapError("content map index is from another index profile; run reindex")

    def rows_for(hashes):
        # Primary-key lookups by hash (never a scan of the whole index).
        hashes = sorted(hashes)
        for i in range(0, len(hashes), 500):
            part = hashes[i:i + 500]
            yield from conn.execute(
                f"SELECT chunk_hash, map_id FROM postings WHERE chunk_hash IN ({','.join('?' * len(part))}) "
                "ORDER BY chunk_hash", part)

    if delta_map_ids is not None:
        delta = sorted(set(delta_map_ids) & set(active_map_ids) if active_map_ids is not None
                       else set(delta_map_ids))
        delta_hashes = set()
        for i in range(0, len(delta), 500):
            part = delta[i:i + 500]
            delta_hashes.update(r[0] for r in conn.execute(
                f"SELECT chunk_hash FROM postings WHERE map_id IN ({','.join('?' * len(part))})", part))
        source = rows_for(delta_hashes)
        delta_set = set(delta)
    else:
        source = conn.execute("SELECT chunk_hash, map_id FROM postings ORDER BY chunk_hash")
        delta_set = None
    active = set(active_map_ids) if active_map_ids is not None else None
    shared, common = {}, 0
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
                if delta_set is not None and left not in delta_set and right not in delta_set:
                    continue
                shared[(left, right)] = shared.get((left, right), 0) + 1

    for chunk_hash, map_id in source:
        if active is not None and map_id not in active:
            continue
        if chunk_hash != group_hash:
            flush()
            group_hash, group = chunk_hash, set()
        group.add(map_id)
    flush()
    involved = sorted({m for pair in shared for m in pair})
    posted = {}
    for i in range(0, len(involved), 500):
        part = involved[i:i + 500]
        posted.update(conn.execute(
            f"SELECT map_id, COUNT(*) FROM postings WHERE map_id IN ({','.join('?' * len(part))}) "
            "GROUP BY map_id", part).fetchall())
    pairs = sorted((pair, count) for pair, count in shared.items()
                   if count >= min(min_shared, posted.get(pair[0], 0), posted.get(pair[1], 0)))
    return pairs, {"common_chunks": common, "pairs": len(pairs)}


def normalized_equal_pairs(conn, map_ids, delta_map_ids=None):
    """Map pairs with the same normalized body (any length, TXT or EPUB).

    With ``delta_map_ids`` only the delta maps' digests are looked up.
    """
    groups = {}
    allowed = set(map_ids)
    if delta_map_ids is not None:
        ids = sorted(set(delta_map_ids) & allowed)
        digests = set()
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            digests.update(r[0] for r in conn.execute(
                f"SELECT normalized_sha256 FROM maps WHERE map_id IN ({','.join('?' * len(part))})", part))
        digests = sorted(digests)
        for i in range(0, len(digests), 500):
            part = digests[i:i + 500]
            for map_id, digest in conn.execute(
                    f"SELECT map_id, normalized_sha256 FROM maps WHERE normalized_sha256 IN "
                    f"({','.join('?' * len(part))})", part):
                if map_id in allowed:
                    groups.setdefault(digest, []).append(map_id)
    else:
        ids = sorted(allowed)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for map_id, digest in conn.execute(
                    f"SELECT map_id, normalized_sha256 FROM maps WHERE map_id IN ({','.join('?' * len(part))})",
                    part):
                groups.setdefault(digest, []).append(map_id)
    pairs = set()
    delta = set(delta_map_ids) if delta_map_ids is not None else None
    for members in groups.values():
        members = sorted(set(members))
        for i, left in enumerate(members):
            for right in members[i + 1:]:
                if delta is None or left in delta or right in delta:
                    pairs.add((left, right))
    return pairs


# --------------------------------------------------------------------------
# Backfill


def identity_key(identity):
    """Failure key of a file without a recorded fingerprint (no path stored)."""
    return "identity:" + ":".join(str(v) for v in identity)


def _targets(state_db, *, include_paths=None):
    """Active house TXT/EPUB files, grouped by raw SHA (every copy kept as a fallback).

    Every fingerprint status is a target (``raw_only`` intakes and merges,
    short texts, damaged texts): a file that cannot be mapped gets a recorded
    failure with its reason instead of silently staying unmapped. The
    fingerprint's normalized SHA is checked only for ``ok`` fingerprints.
    """
    from state_repository import sqlite_file_uri

    conn = sqlite3.connect(sqlite_file_uri(Path(state_db).resolve(), "mode=ro"), uri=True, timeout=30)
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
        if suffix not in (".txt", ".epub"):
            reason = f"unsupported:{suffix or 'none'}"
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        kind = suffix[1:]
        ok = row["status"] == ("ok" if kind == "txt" else "epub_content") or (
            kind == "txt" and row["status"] == "lossless_legacy_text"
            and str(row["encoding"] or "").startswith("lossless:"))
        key = row["raw_sha256"] or f"path:{path}"
        if key in tasks:
            tasks[key]["paths"].append(path)
            continue
        tasks[key] = {"kind": kind, "path": path, "paths": [path], "file_id": row["file_id"],
                      "raw_sha256": row["raw_sha256"], "status": row["status"],
                      "encoding": row["encoding"] if ok else None,
                      "normalized_sha256": row["normalized_sha256"] if kind == "txt" and ok else None}
    return list(tasks.values()), skipped


def _prepare_task(task):
    """Fill the encoding of a TXT whose fingerprint does not give one (one validation read)."""
    if task["kind"] == "txt" and not task.get("encoding"):
        from text_preview import detect_text_encoding

        encoding, error = detect_text_encoding(task["path"])
        if encoding is None:
            # A lightly damaged text without a usable fingerprint: read it
            # the way the fingerprint would (escaped bytes, damage recorded).
            from text_preview import lossless_legacy_text_fingerprint

            legacy = lossless_legacy_text_fingerprint(task["path"])
            if legacy is None:
                raise ContentMapError(f"no strict encoding: {error}")
            return {**task, "encoding": "lossless:" + legacy["encoding"],
                    "normalized_sha256": legacy["normalized_sha256"]}
        task = {**task, "encoding": encoding}
    return task


def _build_task(task):
    """Try each copy with the same raw SHA until one maps; report every failure."""
    errors = []
    for path in task.get("paths") or [task["path"]]:
        attempt = {**task, "path": path}
        try:
            attempt = _prepare_task(attempt)
        except (ContentMapError, OSError) as exc:
            errors.append((type(exc).__name__, str(exc)[:300]))
            continue
        outcome = _build_one(attempt)
        if "map" in outcome:
            return outcome
        errors.append((outcome["error"], outcome.get("detail")))
    return {"task": task, "error": errors[0][0], "detail": " | ".join(f"{e}: {d}" for e, d in errors)[:600]}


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
        self.path.parent.mkdir(parents=True, exist_ok=True)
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
            have = {r[0] for r in conn.execute(
                "SELECT raw_sha256 FROM maps WHERE map_version = ? AND profile = ?",
                (MAP_VERSION, CONTENT_PROFILE_ID))}
            stats = {"targets": len(tasks), "skipped_unsupported": skipped,
                     "already_mapped": 0, "previously_failed": 0, "built": 0,
                     "failed": {}, "read_bytes": 0, "stopped": None}
            pending = []
            for task in tasks:
                task = _resolve_unkeyed(conn, task)
                sha = task["raw_sha256"]
                failure_key = sha or (identity_key(task["identity"]) if task.get("identity") else None)
                if sha and sha in have:
                    stats["already_mapped"] += 1
                elif failure_key and failure_key in failed and not retry_failed:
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
                    try:
                        store_map(conn, built)
                    except (UnicodeEncodeError, ValueError) as exc:
                        # One map that cannot be serialized is that file's
                        # failure, not the end of the run (nothing was written).
                        outcome = {"task": task, "error": "store_error",
                                   "detail": f"{type(exc).__name__}: {exc}"[:300]}
                if "map" in outcome:
                    built = outcome["map"]
                    if (task.get("identity") and not task.get("raw_sha256")
                            and built.identity == task["identity"]):
                        conn.execute("INSERT OR REPLACE INTO file_identities(dev, ino, size, mtime_ns, "
                                     "raw_sha256) VALUES (?, ?, ?, ?, ?)",
                                     (*task["identity"], built.raw_sha256))
                    stats["built"] += 1
                    stats["read_bytes"] += built.read_bytes
                else:
                    key = task.get("raw_sha256") or (
                        identity_key(task["identity"]) if task.get("identity") else None)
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
                # Keep only a few tasks in flight: a finished map is stored and
                # dropped at once, and a budget stop still stores what the
                # running workers already read (nothing is read twice).
                with ProcessPoolExecutor(max_workers=workers) as pool:
                    queue = iter(pending)
                    in_flight = set()
                    try:
                        while True:
                            while (len(in_flight) < workers * 2 and stats["stopped"] is None):
                                task = next(queue, None)
                                if task is None:
                                    break
                                in_flight.add(pool.submit(_build_task, task))
                            if not in_flight:
                                break
                            finished, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                            for future in finished:
                                done += 1
                                handle(future.result(), done)
                            if (max_read_bytes is not None and stats["read_bytes"] >= max_read_bytes
                                    and stats["stopped"] is None):
                                stats["stopped"] = "max_read_bytes"
                    except BaseException:
                        for other in in_flight:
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
    if not Path(cache_path).is_file():
        # Reporting never creates the cache.
        return {"map_version": MAP_VERSION, "targets": len(tasks), "mapped": 0, "unmapped": len(tasks),
                "failures": {}, "skipped_unsupported": skipped, "cache_maps": 0, "cache_postings": 0,
                "cache_exists": False}
    conn = connect_cache(cache_path, create=False)
    try:
        have = {r[0] for r in conn.execute(
            "SELECT raw_sha256 FROM maps WHERE map_version = ? AND profile = ?",
            (MAP_VERSION, CONTENT_PROFILE_ID))}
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
    sub.add_parser("reindex", help="rebuild postings from stored chunks (no file reads)")
    args = parser.parse_args(argv)
    if args.command == "coverage":
        print(json.dumps(coverage_report(args.state_db, args.cache), indent=2, sort_keys=True))
        return 0
    if args.command == "reindex":
        print(json.dumps(reindex(args.cache), indent=2, sort_keys=True))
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
