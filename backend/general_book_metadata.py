"""Edition-aware bibliographic collection for active house files."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
import uuid
import zipfile
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode
from xml.etree.ElementTree import ParseError

import decision_store
from general_book_sources import lookup_books, read_epub_cover, read_epub_metadata
from mutation_io import canonical_absolute_path, mutation_lock_for_roots, opened_regular_file_nofollow
from normalizer import NORMALIZER_VERSION
from platform_catalog import _http_json, titles_match


TABLE = "general_book_metadata"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS general_book_metadata (
    file_id TEXT PRIMARY KEY REFERENCES files(file_id) ON DELETE CASCADE,
    source_revision TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('complete','not_found','review','error','retry')),
    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 1),
    attempted_at TEXT NOT NULL,
    retry_at TEXT,
    review_token TEXT NOT NULL,
    metadata_json TEXT,
    candidates_json TEXT NOT NULL,
    reason TEXT
)
"""
_FILES = """
SELECT f.file_id, f.canonical_path, f.size, f.mtime_ns, f.dev, f.ino,
       f.current_fingerprint_id, f.coordinate_kind, f.volume_num, f.volume_den,
       f.part_num, f.part_den, a.catalog_query_title AS title, a.author, a.unit,
       a.effective_max, a.analyzed_name
FROM files f JOIN file_analysis a USING (file_id)
WHERE f.active=1 AND f.source='house' AND a.catalog_query_title<>''
  AND a.normalizer_version=? AND a.analyzed_size=f.size AND a.analyzed_mtime_ns=f.mtime_ns
"""
_CANDIDATE_SUFFIXES = {".epub", ".txt", ".pdf"}
_FIELDS = ("title", "author", "translator", "publisher", "isbn", "classification",
           "description", "cover_url", "format", "url", "source", "kdc")
_COVER_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif"}
_EDITION_SUFFIX = re.compile(
    r"\s*[\[(](?:개정(?:판)?|리마스터판|무선(?:\s*보급판)?|양장(?:판)?|보급판|전자책|eBook)[\])]\s*$",
    re.IGNORECASE,
)
_EDITION_PREFIX = re.compile(r"^\s*(?:개정판\s*\|\s*|\[(?:전자책|eBook)\]\s*)", re.IGNORECASE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _available(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)
    ).fetchone() is not None


def _revision(file) -> str:
    # Path and ctime do not participate: a managed relocation alone does not
    # justify another remote search for the same file contents and search hints.
    evidence = (
        file["title"], file["author"], file["size"], file["mtime_ns"],
        file["current_fingerprint_id"], Path(file["canonical_path"]).suffix.lower(),
        file["coordinate_kind"], file["volume_num"], file["volume_den"],
        file["part_num"], file["part_den"], file["unit"], file["effective_max"],
    )
    return hashlib.sha256(json.dumps(evidence, ensure_ascii=False).encode()).hexdigest()


def _eligible(file) -> bool:
    suffix = Path(file["canonical_path"]).suffix.lower()
    return (
        suffix in _CANDIDATE_SUFFIXES
        and file["analyzed_name"] == unicodedata.normalize("NFC", Path(file["canonical_path"]).name)
        and file["coordinate_kind"] not in {"episode", "symbol"}
        and file["unit"] != "화"
        and (suffix == ".epub" or file["coordinate_kind"] == "volume" or file["effective_max"] == 0)
    )


def _file(conn, file_id):
    return conn.execute(_FILES + " AND f.file_id=?", (NORMALIZER_VERSION, file_id)).fetchone()


def _attempts(conn, file_ids=None):
    if not _available(conn):
        return {}
    if file_ids is None:
        rows = conn.execute(f"SELECT * FROM {TABLE}")
    else:
        if not file_ids:
            return {}
        placeholders = ",".join("?" for _ in file_ids)
        rows = conn.execute(f"SELECT * FROM {TABLE} WHERE file_id IN ({placeholders})", file_ids)
    return {row["file_id"]: row for row in rows}


def _current_attempt(file, attempt):
    return attempt if attempt and attempt["source_revision"] == _revision(file) else None


def _due(attempt, now):
    return (
        attempt is None or attempt["status"] == "retry"
        or attempt["status"] == "error" and attempt["retry_at"] <= now.isoformat()
    )


# Implied by _eligible (which still decides): most house files are episode
# serials and need not leave SQLite.
_ELIGIBLE_PREFILTER = """
  AND (f.coordinate_kind IS NULL OR f.coordinate_kind NOT IN ('episode', 'symbol'))
  AND (a.unit IS NULL OR a.unit <> '화')
  AND (LOWER(f.canonical_path) LIKE '%.epub' OR f.coordinate_kind = 'volume' OR a.effective_max = 0)
"""


def _targets(conn, now):
    attempts = _attempts(conn)
    targets = []
    counts = Counter()
    for file in conn.execute(_FILES + _ELIGIBLE_PREFILTER + " ORDER BY f.file_id", (NORMALIZER_VERSION,)):
        if not _eligible(file):
            continue
        previous = attempts.get(file["file_id"])
        current = _current_attempt(file, previous)
        counts[current["status"] if current else "new"] += 1
        if _due(current, now):
            targets.append((file, previous))
    return targets, counts


def preview(state_db: Path) -> tuple[int, dict]:
    with closing(decision_store.connect_state_db_readonly(state_db)) as conn, conn:
        conn.execute("BEGIN")
        targets, counts = _targets(conn, _now())
        return len(targets), {"selected_files": len(targets), "states": dict(counts)}


def _public_metadata(attempt):
    return json.loads(attempt["metadata_json"]) if attempt["metadata_json"] else None


def metadata_by_file(conn, files) -> dict:
    """Current evidence for one existing catalog page, in its read transaction."""
    attempts = {}
    for start in range(0, len(files), 500):
        attempts.update(_attempts(conn, [f["file_id"] for f in files[start:start + 500]]))
    return {
        f["file_id"]: _public_metadata(attempt)
        for f in files
        if (attempt := _current_attempt(f, attempts.get(f["file_id"]))) is not None
        and attempt["metadata_json"] is not None
    }


def _public_row(file, row):
    return {
        "file_id": file["file_id"],
        "title": _search_title(file, file["title"]),
        "local_author": file["author"],
        "status": row["status"],
        "metadata": _public_metadata(row),
        "candidates": json.loads(row["candidates_json"]),
        "review_token": row["review_token"],
        "attempted_at": row["attempted_at"],
        "retry_at": row["retry_at"],
        "reason": row["reason"],
    }


def listing(state_db: Path, *, status="review", search="", limit=12, cursor=None) -> dict:
    if status not in {"all", "complete", "not_found", "review", "error", "retry"}:
        raise ValueError("일반도서 수집 상태가 올바르지 않습니다.")
    offset = int(cursor or 0)
    if offset < 0:
        raise ValueError("cursor must be non-negative")
    limit = max(1, min(int(limit), 100))
    term = search.strip().casefold()
    with closing(decision_store.connect_state_db_readonly(state_db)) as conn, conn:
        conn.execute("BEGIN")
        attempts = _attempts(conn)
        rows = []
        if attempts:
            for file in conn.execute(_FILES + " ORDER BY a.catalog_query_title, f.file_id", (NORMALIZER_VERSION,)):
                row = _current_attempt(file, attempts.get(file["file_id"]))
                if row and (status == "all" or row["status"] == status):
                    if not term or term in (file["title"] + " " + (file["author"] or "")).casefold():
                        rows.append((file, row))
        page = [_public_row(file, row) for file, row in rows[offset:offset + limit]]
        return {
            "items": page, "total": len(rows),
            "next_cursor": str(offset + len(page)) if offset + len(page) < len(rows) else None,
        }


_READ_IDENTITY_FIELDS = ("size", "mtime_ns", "dev", "ino")


class SourceChangedError(RuntimeError):
    """The pinned file no longer matches the current house analysis."""


def _read_identity(info):
    return tuple(getattr(info, "st_" + key) for key in _READ_IDENTITY_FIELDS)


@contextmanager
def _open_source(file, house_dir: Path):
    path = Path(file["canonical_path"])
    if not path.is_absolute() or ".." in path.parts:
        raise RuntimeError("하우스 외부 파일은 읽을 수 없습니다.")
    path = canonical_absolute_path(path)
    if not path.is_relative_to(canonical_absolute_path(house_dir)):
        raise RuntimeError("하우스 외부 파일은 읽을 수 없습니다.")
    with opened_regular_file_nofollow(path) as fd:
        # Metadata-only changes can update ctime for every house file. The
        # stable identity and content snapshot are enough for this read.
        identity = _read_identity(os.fstat(fd))
        if any(file[key] is not None and file[key] != value
               for key, value in zip(_READ_IDENTITY_FIELDS, identity)):
            raise SourceChangedError("파일이 바뀌었습니다. 인덱스를 갱신하세요.")
        with os.fdopen(fd, "rb", closefd=False) as source:
            yield source
            if _read_identity(os.fstat(fd)) != identity:
                raise SourceChangedError("파일을 읽는 동안 원본이 바뀌었습니다.")


def _isbn13(raw):
    text = re.sub(r"(?i)^urn:isbn:", "", str(raw or "").strip())
    text = re.sub(r"[\s-]", "", text).upper()
    if re.fullmatch(r"\d{9}[\dX]", text):
        check = sum((10 - n) * (10 if c == "X" else int(c)) for n, c in enumerate(text))
        if check % 11:
            return None
        base = "978" + text[:-1]
        return base + str(-sum(int(c) * (1 + 2 * (n % 2)) for n, c in enumerate(base)) % 10)
    if re.fullmatch(r"97[89]\d{10}", text):
        if sum(int(c) * (1 + 2 * (n % 2)) for n, c in enumerate(text)) % 10 == 0:
            return text
    return None


def _author_key(value):
    # A known creator can come with a translator or an original-language name.
    main = re.split(r"\s+(?:저|지음)(?=\s|$)|\s*[/;,]\s*", value or "", maxsplit=1)[0]
    return "".join(c for c in unicodedata.normalize("NFKC", main).casefold() if c.isalnum())


def _book_title(value):
    title = unicodedata.normalize("NFKC", value or "")
    title = _EDITION_PREFIX.sub("", title)
    title = _EDITION_SUFFIX.sub("", title)
    title = re.sub(r"(?<=\d)\s*\(\s*\d+\s*부\s*\d+\s*권\s*\)\s*$", "", title)
    return re.sub(r"(?<=\d)\s*권\s*$", "", title).strip()


def _search_title(file, title):
    cleaned = _book_title(title) or title
    if (
        file["coordinate_kind"] == "volume" and file["part_num"] is None
        and file["volume_num"] is not None and file["volume_den"] in (None, 1)
    ):
        volume = file["volume_num"]
        if not re.search(rf"(?<!\d){volume}$", cleaned):
            return f"{cleaned} {volume}"
    return cleaned


def _identity_matches(title, candidate_title):
    return titles_match(_book_title(title), _book_title(candidate_title))


def _suitable_title(title, candidate_title):
    if _identity_matches(title, candidate_title):
        return True
    # A subtitle can distinguish editions or similarly named works. Leave the
    # decision to review unless the full title or a local ISBN corroborates it.
    main = re.split(r"\s+[-–—]\s+|\s*[:：]\s*", candidate_title or "", maxsplit=1)[0]
    return _identity_matches(title, main)


def _classifications_by_isbn(isbn: str) -> list[str]:
    api_key = os.environ.get("FILE_CHECK_DATA4LIBRARY_API_KEY", "").strip()
    if not api_key:
        return []
    query = urlencode({"authKey": api_key, "isbn13": isbn, "format": "json"})
    try:
        payload = _http_json(f"https://www.data4library.kr/api/srchDtlList?{query}", 6)
        record = payload["response"]["detail"][0]["book"]
        if _isbn13(record.get("isbn13")) != isbn:
            return []
        code, label = str(record.get("class_no") or "").strip(), str(record.get("class_nm") or "").strip()
        return ["KDC " + " ".join(filter(None, (code, label)))] if code or label else []
    except (OSError, ValueError, TypeError, IndexError, KeyError):
        # API credentials appear in the query, so don't expose exception text.
        return []


def _local_metadata(file, house_dir):
    with _open_source(file, house_dir) as source:
        if Path(file["canonical_path"]).suffix.lower() != ".epub":
            return {}
        try:
            local = read_epub_metadata(source)
        except (ParseError, ValueError, zipfile.BadZipFile):
            # A malformed package still has filename search hints. An
            # unchanged malformed package does not need periodic EPUB retries.
            return {}
    if not any(local.get(key) for key in ("title", "author", "isbn", "has_cover")):
        return {}
    if local.get("has_cover"):
        local["cover_url"] = f"/api/general-books/{quote(file['file_id'], safe='')}/cover"
    local["isbn"] = _isbn13(local.get("isbn"))
    local["format"] = "ebook"
    local["source"] = "epub"
    return {key: local[key] for key in _FIELDS if local.get(key)}


def _merge(local, candidate):
    remote = {key: candidate[key] for key in _FIELDS if candidate.get(key)}
    # Prefer the title, credits and cover of the installed EPUB. Keep the
    # matched product link while recording the edition format independently.
    return {**remote, **local, "source": candidate["source"]}


def _resolve(file, local, search, classification):
    title = _search_title(file, local.get("title") or file["title"])
    author = local.get("author") or file["author"]
    isbn = local.get("isbn")
    found = search(title, author, isbn)
    candidates = [
        item for item in found
        if _suitable_title(title, item.get("title"))
        and (not isbn or _isbn13(item.get("isbn")) == isbn)
    ]
    if isbn:
        confirmed = next((
            item for item in candidates
            if (not author or _author_key(author) == _author_key(item.get("author")))
            and item.get("format") == local.get("format")
        ), None)
        kdc = classification(isbn)
        if kdc:
            local["kdc"] = kdc[0]
        if confirmed:
            return "complete", _merge(local, confirmed), [], None
    if candidates:
        return "review", local or None, candidates, "표지와 판본을 확인하세요."
    if local.get("author") and local.get("cover_url") and (local.get("classification") or local.get("kdc")):
        return "complete", local, [], None
    return "not_found", local or None, [], "일치하는 서지·판본 후보가 없습니다."


def _write_attempt(conn, file, previous, status, metadata, candidates, reason, now):
    current = _file(conn, file["file_id"])
    if not current or not _eligible(current) or _revision(current) != _revision(file):
        return False
    existing = _attempts(conn, [file["file_id"]]).get(file["file_id"])
    if (existing["review_token"] if existing else None) != (previous["review_token"] if previous else None):
        return False
    previous = _current_attempt(current, previous)
    count = (previous["attempt_count"] if previous else 0) + 1
    delay_hours = min(24 * 7, 2 ** min(8, count))
    retry_at = (now + timedelta(hours=delay_hours)).isoformat() if status == "error" else None
    if metadata is None and previous:
        metadata = _public_metadata(previous)
    fields = (
        file["file_id"], _revision(current), status, count, now.isoformat(), retry_at,
        uuid.uuid4().hex, json.dumps(metadata, ensure_ascii=False) if metadata else None,
        json.dumps(candidates, ensure_ascii=False), reason,
    )
    conn.execute(
        f"""
        INSERT INTO {TABLE}(file_id, source_revision, status, attempt_count, attempted_at,
                            retry_at, review_token, metadata_json, candidates_json, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(file_id) DO UPDATE SET source_revision=excluded.source_revision,
            status=excluded.status, attempt_count=excluded.attempt_count,
            attempted_at=excluded.attempted_at, retry_at=excluded.retry_at,
            review_token=excluded.review_token, metadata_json=excluded.metadata_json,
            candidates_json=excluded.candidates_json, reason=excluded.reason
        """,
        fields,
    )
    return True


def collect(state_db: Path, house_dir: Path, *, progress=None, lookup=None, classification=None, now=None) -> dict:
    lookup = lookup or lookup_books
    classification = classification or _classifications_by_isbn
    now = now or _now
    cached = {}

    def search(title, author, isbn):
        key = (title, author, isbn)
        if key not in cached:
            cached[key] = lookup(*key)
        return cached[key]

    with mutation_lock_for_roots(state_db, state_db.parent / TABLE, TABLE):
        with closing(decision_store.connect_state_db(state_db)) as conn:
            targets, _ = _targets(conn, now())
            if targets:
                with decision_store.transaction(conn):
                    conn.execute(_SCHEMA)
            outcomes = Counter()
            for position, (file, previous) in enumerate(targets, 1):
                local = {}
                try:
                    local = _local_metadata(file, house_dir)
                    result = _resolve(file, local, search, classification)
                except SourceChangedError as exc:
                    result = "error", local or None, [], str(exc)
                except (OSError, ValueError, RuntimeError, ParseError, zipfile.BadZipFile) as exc:
                    result = "error", local or None, [], f"수집 일시 오류 ({type(exc).__name__})"
                with decision_store.transaction(conn):
                    saved = _write_attempt(conn, file, previous, *result, now())
                outcomes[result[0] if saved else "stale"] += 1
                if progress and (position == 1 or position == len(targets) or position % 10 == 0):
                    progress(position, len(targets), f"일반도서 {position}/{len(targets)} 확인")
            return {"selected_files": len(targets), "outcome_counts": dict(outcomes)}


def apply_review(state_db: Path, house_dir: Path, *, file_id: str, review_token: str, candidate_id: str | None = None) -> dict:
    """Confirm one displayed candidate, or queue an explicit recheck."""
    with closing(decision_store.connect_state_db(state_db)) as conn, decision_store.transaction(conn):
        file = _file(conn, file_id)
        if not file or not _eligible(file):
            raise KeyError(file_id)
        row = _current_attempt(file, _attempts(conn, [file_id]).get(file_id))
        if not row or row["review_token"] != review_token:
            raise RuntimeError("수집 결과가 바뀌었습니다. 목록을 다시 확인하세요.")
        try:
            with _open_source(file, house_dir):
                pass
        except OSError as exc:
            raise RuntimeError("하우스 파일을 다시 확인하세요.") from exc
        if candidate_id is None:
            if row["status"] not in {"review", "not_found", "error"}:
                raise RuntimeError("재검사 대상을 다시 확인하세요.")
            conn.execute(
                f"UPDATE {TABLE} SET status='retry', retry_at=NULL, review_token=?, reason=? WHERE file_id=?",
                (uuid.uuid4().hex, "수동 재검사 대기", file_id),
            )
        else:
            if row["status"] != "review":
                raise RuntimeError("현재 검토 대기 중인 결과가 아닙니다.")
            candidates = json.loads(row["candidates_json"])
            candidate = next((item for item in candidates if item["id"] == candidate_id), None)
            if not candidate:
                raise ValueError("검토 결과에 없는 상품입니다.")
            metadata = _merge(_public_metadata(row) or {}, candidate)
            conn.execute(
                f"""UPDATE {TABLE} SET status='complete', metadata_json=?, candidates_json='[]',
                    retry_at=NULL, reason=NULL, review_token=? WHERE file_id=?""",
                (json.dumps(metadata, ensure_ascii=False), uuid.uuid4().hex, file_id),
            )
        return _public_row(file, _attempts(conn, [file_id])[file_id])


def cover(state_db: Path, house_dir: Path, file_id: str) -> tuple[bytes, str]:
    with closing(decision_store.connect_state_db_readonly(state_db)) as conn:
        file = _file(conn, file_id)
        if not file or Path(file["canonical_path"]).suffix.lower() != ".epub":
            raise KeyError(file_id)
        row = _current_attempt(file, _attempts(conn, [file_id]).get(file_id))
        local_url = f"/api/general-books/{quote(file_id, safe='')}/cover"
        if not row or (_public_metadata(row) or {}).get("cover_url") != local_url:
            raise KeyError(file_id)
    try:
        with _open_source(file, house_dir) as source:
            result = read_epub_cover(source)
            if result and result[1] in _COVER_TYPES:
                return result
    except (OSError, ValueError, ParseError, zipfile.BadZipFile):
        pass
    raise KeyError(file_id)
