"""Stage 2: read-only evidence for the AI judging open review relations.

``gather`` lists open review relations (by default those without a valid AI
assessment, i.e. the dashboard's AI-pending ones) with both files' current
state and raw SHA, and the stored review evidence. ``coverage`` reads both
files of each gathered relation and reports how much of each side's sentences
appear in the other, and the longest passages only one side has.

Nothing here is a decision: sentence coverage is candidate evidence for the
AI's reading, never proof of a duplicate. The AI writes the judgments as an
``open_review_batch`` for ``review_batch.py plan``; the SHAs recorded by
``gather`` are the ones the AI read (``plan --items`` fills them in).

Output contains book names and excerpts: it is written only as a new file in
an existing private (0700) directory, such as ``.local_docs/review/<run>/``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from pathlib import Path

import decision_store
from ai_review_tools import _decode
from mutation_io import (
    assert_private_directory_fd,
    inspect_epub_spine_text,
    opened_directory_nofollow,
)
from project_paths import STATE_DB
from review_routing import assessed_review_route

EVIDENCE_VERSION = "review-evidence-v1"
_SENTENCE_END = re.compile(r"[.!?。…\"“”'‘’]+")
MIN_SENTENCE_CHARS = 12
EXCERPT_CHARS = 90


def _file_info(conn, file_id):
    row = conn.execute(
        """
        SELECT f.*, fp.raw_sha256, fp.normalized_length, fp.normalized_sha256,
               a.core_title, a.author, a.complete,
               EXISTS(SELECT 1 FROM representatives r WHERE r.file_id = f.file_id) AS representative
        FROM files f
        LEFT JOIN fingerprints fp ON fp.fingerprint_id = f.current_fingerprint_id
        LEFT JOIN file_analysis a ON a.file_id = f.file_id
        WHERE f.file_id = ?
        """,
        (file_id,),
    ).fetchone()
    return {
        "file_id": file_id, "path": row["canonical_path"],
        "name": os.path.basename(row["canonical_path"]), "source": row["source"],
        "active": bool(row["active"]), "exists": os.path.exists(row["canonical_path"]),
        "size": row["size"], "raw_sha256": row["raw_sha256"],
        "normalized_length": row["normalized_length"], "normalized_sha256": row["normalized_sha256"],
        "core": row["core_title"], "author": row["author"], "complete": row["complete"],
        "protected": bool(row["protected"]), "representative": bool(row["representative"]),
        "assignment_state": row["assignment_state"], "variant_id": row["variant_id"],
    }


def gather(conn, *, include_assessed=False):
    """Open review relations with both files, for the AI to judge (read-only)."""
    items = []
    for review in conn.execute(
        "SELECT * FROM review_items WHERE state IN ('pending', 'deferred') ORDER BY review_id"
    ).fetchall():
        route = assessed_review_route(conn, review)
        if route is not None and not include_assessed:
            continue
        try:
            evidence = json.loads(review["evidence_json"] or "{}")
        except ValueError:
            evidence = {"unreadable_evidence": review["evidence_json"]}
        items.append({
            "review_id": review["review_id"], "classification": review["classification"],
            "state": review["state"], "route": route,
            "left": _file_info(conn, review["candidate_file_id"]),
            "right": _file_info(conn, review["reference_file_id"]),
            "evidence": evidence,
        })
    return {"kind": "open_review_items", "version": EVIDENCE_VERSION, "items": items}


def _lossy_decode(raw):
    """Reading aid only: the encoding that replaces the fewest bytes."""
    best = min(
        (raw.decode(encoding, errors="replace") for encoding in ("utf-8", "cp949")),
        key=lambda text: text.count("\ufffd"),
    )
    return best.lstrip("\ufeff")


def normalized_text(path, lossy=None):
    """(normalized body, raw SHA): TXT strict decode, EPUB spine visible text.

    A TXT that fails strict decoding is read with replacement characters and
    named in ``lossy`` (a set), so coverage still guides the AI's reading.
    """
    raw = Path(path).read_bytes()
    if str(path).lower().endswith(".epub"):
        parts = []
        inspect_epub_spine_text(
            path, max_uncompressed_bytes=4 * 1024 ** 3,
            max_spine_member_bytes=512 * 1024 ** 2, text_sink=parts.append, tolerant=True,
        )
        text = "".join(parts)
    else:
        try:
            decoded, _encoding = _decode(raw)
        except ValueError:
            if lossy is None:
                raise
            decoded = _lossy_decode(raw)
            lossy.add(str(path))
        text = re.sub(r"\s+", "", unicodedata.normalize("NFC", decoded))
    return text, hashlib.sha256(raw).hexdigest()


def sentences(text):
    return [part for part in _SENTENCE_END.split(text) if len(part) >= MIN_SENTENCE_CHARS]


def _covered(source, target_set):
    total = sum(map(len, source)) or 1
    return round(sum(len(s) for s in source if s in target_set) / total, 4)


def _only_runs(source, target_set, limit):
    """The longest runs of consecutive sentences missing from the other side."""
    runs, current, start = [], [], 0
    for index, sentence in enumerate(source):
        if sentence in target_set:
            if current:
                runs.append((start, current))
                current = []
        else:
            if not current:
                start = index
            current.append(sentence)
    if current:
        runs.append((start, current))
    runs.sort(key=lambda run: -sum(map(len, run[1])))
    return {
        "runs": len(runs), "chars": sum(sum(map(len, run)) for _start, run in runs),
        "longest": [
            {"position": round(start / max(len(source), 1), 2),
             "chars": sum(map(len, run)), "excerpt": "".join(run)[:EXCERPT_CHARS]}
            for start, run in runs[:limit]
        ],
    }


def compare_pair(left_path, right_path, *, runs=3):
    """Sentence coverage both ways and the longest one-side passages."""
    lossy = set()
    left_text, left_sha = normalized_text(left_path, lossy)
    right_text, right_sha = normalized_text(right_path, lossy)
    left, right = sentences(left_text), sentences(right_text)
    left_set, right_set = set(left), set(right)
    return {
        "left_chars": len(left_text), "right_chars": len(right_text),
        "left_raw_sha256": left_sha, "right_raw_sha256": right_sha,
        "lossy_decode": [side for side, path in (("left", left_path), ("right", right_path))
                         if str(path) in lossy],
        "equal": left_text == right_text,
        "left_in_right": _covered(left, right_set), "right_in_left": _covered(right, left_set),
        "left_only": _only_runs(left, right_set, runs), "right_only": _only_runs(right, left_set, runs),
    }


def coverage(items_doc, *, runs=3):
    results = []
    for item in items_doc["items"]:
        row = {"review_id": item["review_id"], "classification": item["classification"]}
        try:
            row.update(compare_pair(item["left"]["path"], item["right"]["path"], runs=runs))
            # A file changed since gather: the AI must gather again.
            row["sha_matches_gather"] = (
                row["left_raw_sha256"] == item["left"]["raw_sha256"]
                and row["right_raw_sha256"] == item["right"]["raw_sha256"]
            )
        except Exception as exc:  # noqa: BLE001 - reported per pair, never fatal
            row["error"] = f"{type(exc).__name__}: {exc}"
        results.append(row)
    return {"kind": "open_review_coverage", "version": EVIDENCE_VERSION,
            "purpose": "candidate evidence for the AI; not a duplicate proof", "pairs": results}


def write_private(payload, output):
    path = Path(output)
    with opened_directory_nofollow(path.parent) as directory:
        assert_private_directory_fd(directory)
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=1)
            stream.write("\n")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(STATE_DB))
    sub = parser.add_subparsers(dest="command", required=True)
    g = sub.add_parser("gather", help="open review relations with both files (read-only)")
    g.add_argument("--output", required=True)
    g.add_argument("--include-assessed", action="store_true",
                   help="also relations the AI already assessed")
    c = sub.add_parser("coverage", help="sentence coverage of each gathered pair (reads files)")
    c.add_argument("--items", required=True)
    c.add_argument("--output", required=True)
    c.add_argument("--runs", type=int, default=3, help="one-side passages to excerpt per side")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == "gather":
            conn = decision_store.connect_state_db_readonly(args.db)
            try:
                payload = gather(conn, include_assessed=args.include_assessed)
            finally:
                conn.close()
            write_private(payload, args.output)
            print(f"{len(payload['items'])} open relations -> {args.output}")
        else:
            with open(args.items, encoding="utf-8") as handle:
                items_doc = json.load(handle)
            payload = coverage(items_doc, runs=args.runs)
            write_private(payload, args.output)
            stale = sum(not row.get("sha_matches_gather", False) for row in payload["pairs"])
            print(f"{len(payload['pairs'])} pairs -> {args.output} (stale or unreadable: {stale})")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
