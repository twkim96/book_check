"""Stage 2: read-only evidence for the AI judging open review relations.

``gather`` lists open review relations (by default those without a valid AI
assessment, i.e. the dashboard's AI-pending ones) with both files' current
state and raw SHA, and the stored review evidence. ``coverage`` reads both
files of each gathered relation and reports how much of each side's sentences
appear in the other, and the longest passages only one side has.

``triage`` sorts the gathered pairs by the stage-2 criteria (a side whose
one-side text is only scattered revisions can go; blocks both ways need a
merge); ``packet`` writes them as one reading text. ``merge-trial`` runs
``merge_candidates.suggest`` both ways on the merge candidates, ``merge-joins``
shows each insertion boundary of a built candidate, ``merge-gaps`` lists the
lines of each original it leaves uncovered, and ``draft-batch`` turns
the AI's per-pair decisions (by side) into an ``open_review_batch``. The
procedure and criteria are in ``docs/operations/ai-review-tools.md``.

Nothing here is a decision: sentence coverage is candidate evidence for the
AI's reading, never proof of a duplicate. The AI writes the judgments as an
``open_review_batch`` for ``review_batch.py plan``; the SHAs recorded by
``gather`` are the ones the AI read (``plan --items`` fills them in).

Output contains book names and excerpts: it is written only as a new file in
an existing private (0700) directory, such as ``.local_docs/review/<run>/``.
"""

from __future__ import annotations

import argparse
import codecs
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
# A one-side run this long (normalized chars) is a passage, not a revision:
# the same bound as a merge insertion (merge_candidates.MIN_INSERT_CHARS).
BLOCK_CHARS = 500
# A side may go only when this share of its sentences is in the other side.
CONTAINED_SHARE = 0.85
# Both sides below this share: probably different works (read to confirm).
LOW_OVERLAP_SHARE = 0.15
# Blocks both ways but neither side half in the other: two works in one file
# or a compilation, not copies missing chapters (merging would interleave).
MERGE_OVERLAP_SHARE = 0.5
CONTEXT_LINES = 2
CONTEXT_CHARS = 110
_URL = re.compile(r"https?://|www\.", re.IGNORECASE)
_HAN = re.compile(r"[\u4e00-\u9fff]")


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
    """Reading aid only: the encoding that replaces the fewest bytes.

    A UTF-16 file with a stray trailing byte fails strict decoding; read as
    UTF-8 or CP949 it would be all replacement characters, so its BOM's
    codec is tried too.
    """
    encodings = ["utf-8", "cp949"]
    if raw.startswith(codecs.BOM_UTF16_LE):
        encodings.append("utf-16-le")
    elif raw.startswith(codecs.BOM_UTF16_BE):
        encodings.append("utf-16-be")
    best = min(
        (raw.decode(encoding, errors="replace") for encoding in encodings),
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
    sizes = [sum(map(len, run)) for _start, run in runs]
    return {
        "runs": len(runs), "chars": sum(sizes),
        "blocks": sum(size >= BLOCK_CHARS for size in sizes),
        "block_chars": sum(size for size in sizes if size >= BLOCK_CHARS),
        "scattered_chars": sum(size for size in sizes if size < BLOCK_CHARS),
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
    damage = {}
    for side, path, text in (("left", left_path, left_text), ("right", right_path, right_text)):
        if str(path) in lossy:
            # Where the replaced bytes sit, in tenths of the file.
            bins = [0] * 10
            for match in re.finditer("\ufffd", text):
                bins[min(9, match.start() * 10 // max(1, len(text)))] += 1
            damage[side] = {"replacement_chars": sum(bins), "bins": bins}
    return {
        "damage": damage,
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


def _extension(info):
    name = info["name"]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _triage_pair(item, row):
    """One gathered pair sorted by the stage-2 criteria (a proposal, not a decision)."""
    left, right = item["left"], item["right"]
    out = {"review_id": item["review_id"], "classification": item["classification"]}
    if row is None or "error" in row:
        return {**out, "class": "read_error", "detail": (row or {}).get("error", "no coverage row")}
    if not row.get("sha_matches_gather", False):
        return {**out, "class": "stale", "detail": "a file changed since gather: gather again"}
    sides = {}
    for side, other, share in (("left", "right", row["left_in_right"]), ("right", "left", row["right_in_left"])):
        only, info = row[f"{side}_only"], item[side]
        sides[side] = {
            "in_other": share, "unique_chars": only["chars"], "blocks": only.get("blocks", 0),
            "block_chars": only.get("block_chars", 0), "scattered_chars": only.get("scattered_chars", 0),
            "lossy": side in row["lossy_decode"], "source": info["source"],
            "guarded": [flag for flag in ("protected", "representative") if info[flag]]
                       + (["variant"] if info["variant_id"] else []),
        }
    out["sides"] = sides
    extensions = {_extension(left), _extension(right)}
    if len(extensions) > 1:
        return {**out, "class": "format_differs", "detail": "different formats of one book are all kept"}
    if "epub" in extensions:
        return {**out, "class": "epub", "detail": "EPUB pairs are read; merges are TXT only"}
    # A side can go when everything only it has is scattered revisions
    # (no run of BLOCK_CHARS) and most of it is in the other side.
    content_ok = [side for side, v in sides.items()
                  if v["blocks"] == 0 and v["in_other"] >= CONTAINED_SHARE]
    eligible = [side for side in content_ok
                if not ({"protected", "representative"} & set(sides[side]["guarded"]))]
    if eligible:
        if len(eligible) == 2:
            lossy = [side for side in eligible if sides[side]["lossy"]]
            discard = lossy[0] if len(lossy) == 1 else min(
                eligible, key=lambda side: (sides[side]["unique_chars"], side))
        else:
            discard = eligible[0]
        keep = "right" if discard == "left" else "left"
        proposal = {"discard": discard, "keep": keep}
        if sides[keep]["lossy"] and not sides[discard]["lossy"]:
            return {**out, **proposal, "class": "keep_would_be_lossy",
                    "detail": "the side to keep fails strict decoding: read before choosing"}
        if sides[keep]["source"] != "house":
            return {**out, **proposal, "class": "keep_not_in_house",
                    "detail": "accept the kept file first; discard it in a later batch"}
        return {**out, **proposal, "class": "discard_candidate",
                "detail": "the other side's one-side text is only scattered revisions"}
    if content_ok:
        return {**out, "class": "guarded",
                "detail": "the side that could go is protected or a representative"}
    if max(v["in_other"] for v in sides.values()) < LOW_OVERLAP_SHARE:
        return {**out, "class": "low_overlap", "detail": "little shared text: probably different works"}
    if all(v["blocks"] for v in sides.values()):
        if max(v["in_other"] for v in sides.values()) < MERGE_OVERLAP_SHARE:
            return {**out, "class": "partial_overlap",
                    "detail": "under half shared: a compilation or two works in one file; read"}
        return {**out, "class": "merge_candidate", "detail": "one-side blocks both ways: try merge-trial"}
    return {**out, "class": "read_needed", "detail": "blocks on one side, or revisions beyond the contained share"}


def triage(items_doc, coverage_doc):
    rows = {row["review_id"]: row for row in coverage_doc["pairs"]}
    pairs = [_triage_pair(item, rows.get(item["review_id"])) for item in items_doc["items"]]
    counts = {}
    for pair in pairs:
        counts[pair["class"]] = counts.get(pair["class"], 0) + 1
    return {"kind": "open_review_triage", "version": EVIDENCE_VERSION,
            "thresholds": {"block_chars": BLOCK_CHARS, "contained_share": CONTAINED_SHARE,
                           "low_overlap_share": LOW_OVERLAP_SHARE, "merge_overlap_share": MERGE_OVERLAP_SHARE},
            "purpose": "proposals for the AI's reading; not decisions", "counts": counts, "pairs": pairs}


def _side_line(info, row, side):
    flags = [info["source"], info["assignment_state"] or "-"]
    flags += [flag.upper() for flag in ("protected", "representative") if info[flag]]
    if info["variant_id"]:
        flags.append("variant")
    other = "right" if side == "left" else "left"
    share = row.get(f"{side}_in_{other}")
    chars = row.get(f"{side}_chars")
    damage = (row.get("damage") or {}).get(side)
    text = f"{side[0].upper()} {info['name']} | {info['size']:,}B | {','.join(flags)}"
    if chars is not None:
        text += f" | chars={chars:,} in_{other[0].upper()}={share:.4f}"
    if damage:
        text += f" | fffd={damage['replacement_chars']} bins={damage['bins']}"
    return text


def packet(items_doc, coverage_doc, triage_doc=None, *, classes=None):
    """One reading text: per pair both files, coverage and the longest one-side runs."""
    rows = {row["review_id"]: row for row in coverage_doc["pairs"]}
    sorted_by = {pair["review_id"]: pair for pair in (triage_doc or {}).get("pairs", [])}
    lines = []
    for item in items_doc["items"]:
        rid, row = item["review_id"], rows.get(item["review_id"], {})
        tri = sorted_by.get(rid, {})
        if classes and tri.get("class") not in classes:
            continue
        prior = (item.get("evidence") or {}).get("prior_verdict") if isinstance(item.get("evidence"), dict) else None
        head = f"=== #{rid} {item['classification']}"
        if tri:
            head += f" [{tri['class']}" + (f" discard={tri['discard']}" if tri.get("discard") else "") + "]"
        if prior:
            head += f" prior={prior.get('verdict')}"
        lines.append(head)
        if "error" in row:
            lines.append(f"  error: {row['error']}")
        for side in ("left", "right"):
            lines.append(_side_line(item[side], row, side))
        for side in ("left", "right"):
            only = row.get(f"{side}_only")
            if not only:
                continue
            lines.append(f"  {side}-only: runs={only['runs']} chars={only['chars']:,} "
                         f"blocks={only.get('blocks', '?')} block_chars={only.get('block_chars', 0):,}")
            for run in only["longest"]:
                lines.append(f"    @{run['position']:.2f} {run['chars']:,}c: {run['excerpt']}")
    return "\n".join(lines) + "\n"


def _flags(info):
    return [flag for flag in ("protected", "representative") if info[flag]] + (
        ["variant"] if info["variant_id"] else [])


def merge_trial(state_db, items_doc, review_ids):
    """``merge_candidates.suggest`` both ways per pair: would both originals be covered?"""
    import merge_candidates

    items = {item["review_id"]: item for item in items_doc["items"]}
    results = []
    for rid in review_ids:
        item = items[rid]
        guarded = {side: _flags(item[side]) for side in ("left", "right")}
        row = {"review_id": rid, "guarded": guarded, "directions": {}}
        for base, donor in (("left", "right"), ("right", "left")):
            base_id, donor_id = item[base]["file_id"], item[donor]["file_id"]
            try:
                manifest = merge_candidates.suggest(state_db, base_id, donor_id)
            except Exception as exc:  # noqa: BLE001 - reported per direction
                row["directions"][f"base_{base}"] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
                continue
            suggestion = manifest["suggestion"]
            cov = suggestion["expected_coverage"]

            def adoptable(file_id):
                c = cov[file_id]
                return c["covered"] and c["revision_chars"] <= c["source_chars"] * merge_candidates.MAX_REVISION_SHARE

            row["directions"][f"base_{base}"] = {
                "insertions": len(manifest["insertions"]), "inserted_chars": suggestion["inserted_chars"],
                "skipped_blocks": suggestion["skipped_blocks"],
                "both_covered": adoptable(base_id) and adoptable(donor_id),
                "coverage": {side: {k: cov[fid][k] for k in ("covered", "missing_chars", "revision_chars",
                                                             "source_chars")}
                             for side, fid in ((base, base_id), (donor, donor_id))},
            }
        ok = [(d["inserted_chars"], name) for name, d in row["directions"].items() if d.get("both_covered")]
        if ok:
            row["best_base"] = min(ok)[1].removeprefix("base_")
            # A protected or representative original leaves only by handing
            # its role to the merged copy; merge-plan decides whether it can.
            row["needs_handover"] = any(flag in ("protected", "representative")
                                        for side in ("left", "right") for flag in guarded[side])
            row["class"] = "mergeable"
        elif all("error" in d for d in row["directions"].values()):
            row["class"] = "error"
        else:
            row["class"] = "not_covered"
        results.append(row)
    counts = {}
    for row in results:
        counts[row["class"]] = counts.get(row["class"], 0) + 1
    return {"kind": "merge_trial", "version": EVIDENCE_VERSION, "counts": counts, "pairs": results}


def _context(text, *, before):
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    picked = lines[-CONTEXT_LINES:] if before else lines[:CONTEXT_LINES]
    return [line[:CONTEXT_CHARS] for line in picked]


def _norm_lines(lines):
    return [re.sub(r"\s+", "", unicodedata.normalize("NFC", line)) for line in lines]


def merge_joins(state_db, build_path):
    """Each insertion boundary of a built candidate, and whether the donor's
    own neighbours there match the base's (a seamless join)."""
    import merge_candidates
    import quarantine_review

    report = merge_candidates._load(build_path)
    candidate = Path(report["candidate_path"]).read_bytes().decode("utf-8")
    manifest = report["manifest"]
    donors = {}
    conn = quarantine_review.open_readonly(state_db)
    try:
        for insertion in manifest["insertions"]:
            donor = insertion["donor"]
            if donor["file_id"] not in donors:
                donors[donor["file_id"]] = merge_candidates._source(
                    conn, donor["file_id"], donor["raw_sha256"], allow_held=True)[1]
    finally:
        conn.close()
    window = CONTEXT_CHARS * 40
    joins = []
    for segment in report["segments"]:
        if segment["kind"] != "insert":
            continue
        start, end = segment["output_range"]
        source_start, source_end = segment["source_range"]
        donor_text = donors[segment["file_id"]]
        block = candidate[start:end]
        base_before = _context(candidate[max(0, start - window):start], before=True)
        base_after = _context(candidate[end:end + window], before=False)
        donor_before = _context(donor_text[max(0, source_start - window):source_start], before=True)
        donor_after = _context(donor_text[source_end:source_end + window], before=False)
        block_lines = [line for line in block.split("\n") if line.strip()]
        joins.append({
            "insertion": segment["insertion"], "output_range": [start, end], "chars": end - start,
            "lines": len(block_lines),
            "seamless_before": _norm_lines(base_before) == _norm_lines(donor_before) if donor_before else None,
            "seamless_after": _norm_lines(base_after) == _norm_lines(donor_after) if base_after else None,
            "urls": len(_URL.findall(block)),
            "han_share": round(len(_HAN.findall(block)) / max(1, len(block)), 4),
            "base_before": base_before, "block_head": _context(block, before=False),
            "block_tail": _context(block, before=True), "base_after": base_after,
            "donor_before": donor_before, "donor_after": donor_after,
        })
    return {"kind": "merge_joins", "version": EVIDENCE_VERSION, "candidate_sha256": report["candidate_sha256"],
            "coverage": report["coverage"], "joins": joins}


GAP_TEXT_CHARS = 1200
GAP_PROBE_CHARS, GAP_PROBE_STEP = 40, 80


def _found_elsewhere(body, folded_candidate):
    """Share of the range's normalized 40-char probes the candidate holds
    anywhere (moved or repeated text is not lost)."""
    import merge_candidates

    folded = merge_candidates._normalized(body)
    probes = [folded[i:i + GAP_PROBE_CHARS] for i in range(0, max(1, len(folded) - GAP_PROBE_CHARS + 1),
                                                           GAP_PROBE_STEP)]
    probes = [probe for probe in probes if probe]
    return round(sum(probe in folded_candidate for probe in probes) / len(probes), 3) if probes else 1.0


def gap_ranges(text, missing, folded_candidate):
    """Missing line numbers as readable ranges (blank lines join a range).

    Each range has 1-based ``lines`` (as in ``disposable_spans``), normalized
    ``chars``, ``found_elsewhere``, its text (long ones cut in the middle) and
    the two non-blank lines before and after.
    """
    import merge_candidates

    lines = text.splitlines()
    ranges = []
    for number in sorted(missing):
        last = ranges[-1]["lines"][1] if ranges else None
        if last is not None and all(not lines[n - 1].strip() for n in range(last + 1, number)):
            ranges[-1]["lines"][1] = number
        else:
            ranges.append({"lines": [number, number]})
    for item in ranges:
        first, last = item["lines"]
        body = "\n".join(lines[first - 1:last])
        before = [line for line in lines[max(0, first - 6):first - 1] if line.strip()][-2:]
        after = [line for line in lines[last:last + 5] if line.strip()][:2]
        item.update({
            "chars": len(merge_candidates._normalized(body)),
            "found_elsewhere": _found_elsewhere(body, folded_candidate),
            "text": body if len(body) <= GAP_TEXT_CHARS
            else body[:GAP_TEXT_CHARS // 2] + "\n[...]\n" + body[-GAP_TEXT_CHARS // 2:],
            "before": before, "after": after})
    return ranges


def merge_gaps(state_db, build_path, review_path=None):
    """The lines of each original a built candidate does not cover.

    Line numbers are 1-based as in a join review's ``disposable_spans``, so
    a range read here can be named there (``afterword``, ``notice``...) or
    answered by a better manifest. ``found_elsewhere`` is the share of the
    range's text the candidate holds anywhere: text moved or repeated in the
    original is not lost (``duplicate``). Lines the review already waives are
    left out.
    """
    import merge_candidates
    import quarantine_review

    report = merge_candidates._load(build_path)
    candidate = Path(report["candidate_path"]).read_bytes().decode("utf-8")
    shas = {file_id: info["raw_sha256"] for file_id, info in report["sources"].items()}
    waived = merge_candidates._disposable_lines(_load_json(review_path), shas) if review_path else {}
    sources = []
    folded_candidate = merge_candidates._normalized(candidate)
    conn = quarantine_review.open_readonly(state_db)
    try:
        texts = {file_id: merge_candidates._source(conn, file_id, sha, allow_held=True)[1]
                 for file_id, sha in shas.items()}
    finally:
        conn.close()
    manifest = report.get("manifest") or {}
    base = (manifest.get("base") or {}).get("file_id")
    for file_id, text in texts.items():
        missing = []
        # Lines a removal cut are held by another file, proved at build time.
        held = merge_candidates._held_lines(manifest, text) if file_id == base else frozenset()
        coverage = merge_candidates._coverage(text, candidate, waived.get(file_id, frozenset()), missing,
                                              held_lines=held)
        sources.append({"file_id": file_id, "raw_sha256": shas[file_id], "coverage": coverage,
                        "ranges": gap_ranges(text, missing, folded_candidate)})
    return {"kind": "merge_gaps", "version": EVIDENCE_VERSION, "candidate_sha256": report["candidate_sha256"],
            "sources": sources}


def draft_batch(items_doc, decisions_doc):
    """An ``open_review_batch`` from the AI's decisions written by side.

    Each decision: ``review_id``, ``action`` and ``reason``; ``discard`` or
    ``accept`` name a side (``left``/``right``) instead of a file ID;
    ``decide`` takes ``verdict`` (and ``variant_kind``); ``merge`` takes
    ``build`` and ``join_review``. A discard or merge that overturns
    earlier keep-apart decisions names them in ``supersedes``. ``review_batch.py plan --items`` then
    fills in the SHAs gathered.
    """
    items = {item["review_id"]: item for item in items_doc["items"]}
    entries = []
    for decision in decisions_doc["decisions"]:
        rid, action = decision.get("review_id"), decision.get("action")
        if rid not in items:
            raise ValueError(f"review {rid}: not in the gathered items")
        if not str(decision.get("reason") or "").strip():
            raise ValueError(f"review {rid}: a decision gives a reason")
        entry = {"review_id": rid, "action": action, "reason": decision["reason"]}
        if action in ("discard", "accept"):
            side = decision.get(action)
            if side not in ("left", "right"):
                raise ValueError(f"review {rid}: {action} names a side, left or right")
            entry["file_id"] = items[rid][side]["file_id"]
        elif action == "decide":
            if not decision.get("verdict"):
                raise ValueError(f"review {rid}: decide needs a verdict")
            entry["verdict"] = decision["verdict"]
            if decision.get("variant_kind"):
                entry["variant_kind"] = decision["variant_kind"]
        elif action == "merge":
            if not decision.get("build") or not decision.get("join_review"):
                raise ValueError(f"review {rid}: merge names its build report and join review")
            entry["build"], entry["join_review"] = decision["build"], decision["join_review"]
        elif action == "extract":
            side = decision.get("extract")
            if side not in ("left", "right"):
                raise ValueError(f"review {rid}: extract names a side, left or right")
            if any(decision.get(key) is None for key in ("start", "end", "name")):
                raise ValueError(f"review {rid}: extract names start, end and name")
            entry.update(file_id=items[rid][side]["file_id"], start=decision["start"], end=decision["end"],
                         name=decision["name"])
        else:
            raise ValueError(f"review {rid}: unknown action {action!r}")
        if action in ("discard", "merge") and decision.get("supersedes"):
            entry["supersedes"] = list(decision["supersedes"])
        entries.append(entry)
    return {"kind": "open_review_batch", "entries": entries}


def _load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def write_private_text(text, output):
    path = Path(output)
    with opened_directory_nofollow(path.parent) as directory:
        assert_private_directory_fd(directory)
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)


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
    t = sub.add_parser("triage", help="sort the pairs by the stage-2 criteria (no file reads)")
    t.add_argument("--items", required=True)
    t.add_argument("--coverage", required=True)
    t.add_argument("--output", required=True)
    k = sub.add_parser("packet", help="one reading text of the pairs (no file reads)")
    k.add_argument("--items", required=True)
    k.add_argument("--coverage", required=True)
    k.add_argument("--triage", help="label pairs with their triage class")
    k.add_argument("--class", dest="classes", action="append", help="only pairs of this triage class")
    k.add_argument("--output", required=True)
    m = sub.add_parser("merge-trial", help="merge-suggest both ways per pair (read-only)")
    m.add_argument("--items", required=True)
    m.add_argument("--triage", help="take the merge_candidate pairs from a triage")
    m.add_argument("--review-id", type=int, action="append", dest="review_ids")
    m.add_argument("--output", required=True)
    j = sub.add_parser("merge-joins", help="insertion boundaries of a merge build (read-only)")
    j.add_argument("--build", required=True, help="merge-build report")
    j.add_argument("--output", required=True)
    gp = sub.add_parser("merge-gaps", help="lines of each original a merge build leaves uncovered (read-only)")
    gp.add_argument("--build", required=True, help="merge-build report")
    gp.add_argument("--review", help="join review whose disposable spans are already waived")
    gp.add_argument("--output", required=True)
    d = sub.add_parser("draft-batch", help="open_review_batch from decisions written by side")
    d.add_argument("--items", required=True)
    d.add_argument("--decisions", required=True)
    d.add_argument("--output", required=True)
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
        elif args.command == "coverage":
            payload = coverage(_load_json(args.items), runs=args.runs)
            write_private(payload, args.output)
            stale = sum(not row.get("sha_matches_gather", False) for row in payload["pairs"])
            print(f"{len(payload['pairs'])} pairs -> {args.output} (stale or unreadable: {stale})")
        elif args.command == "triage":
            payload = triage(_load_json(args.items), _load_json(args.coverage))
            write_private(payload, args.output)
            print(json.dumps(payload["counts"], sort_keys=True), "->", args.output)
        elif args.command == "packet":
            text = packet(_load_json(args.items), _load_json(args.coverage),
                          _load_json(args.triage) if args.triage else None, classes=args.classes)
            write_private_text(text, args.output)
            print(f"{text.count('=== #')} pairs, {len(text):,} chars -> {args.output}")
        elif args.command == "merge-trial":
            ids = list(args.review_ids or [])
            if args.triage:
                ids += [p["review_id"] for p in _load_json(args.triage)["pairs"] if p["class"] == "merge_candidate"]
            if not ids:
                raise ValueError("name pairs with --review-id or --triage")
            payload = merge_trial(args.db, _load_json(args.items), sorted(set(ids)))
            write_private(payload, args.output)
            print(json.dumps(payload["counts"], sort_keys=True), "->", args.output)
        elif args.command == "merge-joins":
            payload = merge_joins(args.db, args.build)
            write_private(payload, args.output)
            seams = [(j["seamless_before"], j["seamless_after"]) for j in payload["joins"]]
            print(f"{len(seams)} insertions, seamless (before, after): {seams} -> {args.output}")
        elif args.command == "merge-gaps":
            payload = merge_gaps(args.db, args.build, args.review)
            write_private(payload, args.output)
            for source in payload["sources"]:
                print(f"{source['file_id']}: {len(source['ranges'])} ranges, "
                      f"{source['coverage']['missing_chars']} chars uncovered")
            print("->", args.output)
        else:
            payload = draft_batch(_load_json(args.items), _load_json(args.decisions))
            write_private(payload, args.output)
            print(f"{len(payload['entries'])} entries -> {args.output}")
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
