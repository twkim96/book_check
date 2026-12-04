"""Source-span merge: fill a copy's missing chapters from another copy (TXT only).

A merge keeps one copy (the base, usually the most complete edition) byte for
byte and inserts, at line boundaries of the base, passages copied verbatim
from other copies (donors). Example: the newest edition runs to chapter 500
but lacks chapter 305; chapter 305 is taken from the older copy and the older
copy is then quarantined. No text is written by hand: the manifest lists only
file IDs, raw SHAs, decoded character offsets and anchors (plus an explicit
line-break join when the base does not end with one), so the candidate can be
rebuilt from the manifest alone and checked byte for byte.

Flow (docs/design/stage3-sweep.md, 5):

1. the AI picks insertion points and donor spans and writes a manifest;
2. ``build`` makes the candidate deterministically and verifies it;
3. the AI reads the splice points and writes a join review, which may name
   disposable spans (afterword, greetings, notices...) of an original that
   the merge left out on purpose;
4. ``plan`` (read-only) re-derives the candidate and every original's
   containment from the current files and lists the adoption;
5. ``apply`` adopts it through the managed house intake and user quarantine
   under one actual run, then rebuilds the house file from the manifest.

Every base/donor pair's latest opinion must be ``merge_needed`` on the same
bytes (a sweep file-pair verdict, or a stage-2 verdict on a held quarantine).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import unicodedata
from pathlib import Path

import decision_store
import quarantine_pipeline
import quarantine_review
import representative_handover
from mutation_io import (
    copy_no_clobber,
    ensure_directory_nofollow,
    inspect_regular_file,
    mutation_lock_for_roots,
)
from quarantine_review import QuarantineReviewError

TOOL_VERSION = "merge-candidates-5"
MIN_INSERT_CHARS = 500          # normalized characters per insertion
PROBE_CHARS = 100
QUARANTINE_SUBDIR = "merged_originals"
STAGING_DIR = ".merge_staging"
PROOF_DIR_NAME = "merge_proofs"       # beside the state DB; one write-once file per adopted candidate
MERGE_REASON_PREFIX = "user_approval:merge:"
DISPOSABLE_KINDS = frozenset({"afterword", "greeting", "notice", "ad", "site_text", "toc", "duplicate"})
MAX_DISPOSABLE_SHARE = 0.10     # disposable spans may waive at most this share of an original
# Revision-level differences are disposable (2026-12-04 user decision). In an
# original's gap (lines the in-order chain did not match), a line counts as a
# revision when the candidate, between the same anchors, has a line at least
# this similar; a gap whose unexplained rest is shorter than REVISION_GAP_CHARS
# is a scattered small difference. More than MAX_REVISION_SHARE of an original
# in revisions is a rewrite, not a revision, and keeps the original.
REVISION_LINE_RATIO = 0.8
REVISION_GAP_CHARS = 500
REVISION_LOOKAHEAD = 8
MAX_REVISION_SHARE = 0.15
# A line repeated more often than this in the candidate (a separator, a short
# exclamation) is matched by count, not placed on the in-order chain.
FREQUENT_LINE_OCCURRENCES = 8
# Only short lines (separators, short exclamations) are matched by count;
# a longer repeated line keeps its order (review C2).
FREQUENT_LINE_MAX_CHARS = 80
# An original no encoding decodes strictly (a few broken bytes) is read with
# replacement characters; its encoding is recorded with this suffix and the
# damage it carries into the merged copy is reported (``replacement_chars``).
LOSSY_SUFFIX = "+replace"
REPLACEMENT = "\ufffd"
BOM = "\ufeff"
MAX_SOURCE_BYTES = 256 * 1024 * 1024
_WS = re.compile(r"\s+")


def _normalized(text):
    return _WS.sub("", unicodedata.normalize("NFC", text))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value) -> str:
    return _sha(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())


def _load(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise QuarantineReviewError(f"cannot read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise QuarantineReviewError(f"{path} must contain a JSON object")
    return payload


def _file_row(conn, file_id):
    row = conn.execute(
        "SELECT f.*, fp.raw_sha256 AS fp_raw_sha256, fp.encoding AS fp_encoding, fp.status AS fp_status, "
        "EXISTS (SELECT 1 FROM representatives r WHERE r.file_id = f.file_id) AS representative "
        "FROM files f LEFT JOIN fingerprints fp ON fp.fingerprint_id = f.current_fingerprint_id "
        "WHERE f.file_id = ?", (file_id,)).fetchone()
    return dict(row) if row else None


def _held_operation(conn, file_id):
    """The undisposed quarantine of a file held for a merge (hold_merge), if any."""
    row = conn.execute(
        "SELECT o.operation_id FROM operations o JOIN quarantine_items i ON i.operation_id = o.operation_id "
        "WHERE o.file_id = ? AND o.state = 'committed' AND i.state = 'hold_merge' "
        "ORDER BY o.operation_id DESC LIMIT 1", (file_id,)).fetchone()
    return row[0] if row else None


def _read_exact(path, encoding, raw_sha256, label):
    """(text, encoding) of an original whose bytes are ``raw_sha256``.

    Offsets are in the decoded text with original line endings. A file that
    no encoding decodes strictly is read with the encoding that replaces the
    fewest bytes; the returned encoding then ends in ``+replace`` (the build
    records it, so every later read decodes the same way).
    """
    if encoding and encoding.endswith(LOSSY_SUFFIX):
        raw = quarantine_review._read_raw(path, MAX_SOURCE_BYTES)
        used = encoding[:-len(LOSSY_SUFFIX)]
        text = raw.decode(used, errors="replace")
    else:
        try:
            raw, used, _ = quarantine_review._read_text(path, encoding, MAX_SOURCE_BYTES)   # no-follow, identity-stable
            text = raw.decode(used, errors="strict")
        except QuarantineReviewError as exc:
            if not str(exc).startswith("strict text decoding failed"):
                raise
            raw = quarantine_review._read_raw(path, MAX_SOURCE_BYTES)
            used, text = _least_damaged(raw)
            used += LOSSY_SUFFIX
    if _sha(raw) != raw_sha256:
        raise QuarantineReviewError(f"{label}: file bytes differ from the manifest SHA")
    return text, used


def _least_damaged(raw):
    """(encoding, text) replacing the fewest bytes (ties: the first listed)."""
    names = ["utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8", "cp949"]
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        names.append("utf-16-le" if raw.startswith(b"\xff\xfe") else "utf-16-be")
    decoded = [(name, raw.decode(name, errors="replace")) for name in names]
    return min(decoded, key=lambda item: item[1].count(REPLACEMENT))


# A line read with replacement characters is text in another encoding, not
# a few broken bytes, when this share of it is replaced and another encoding
# reads it strictly as mostly Hangul (Pro C10).
RECOVERABLE_REPLACED_SHARE = 0.2
RECOVERABLE_HANGUL_SHARE = 0.5
RECOVERABLE_MIN_CHARS = 10


def recoverable_damage(path, encoding):
    """Text a lossy (``+replace``) read lost that another encoding reads.

    ``_least_damaged`` picks one encoding for the whole file; a file that
    mixes encodings (a CP949 ending in a UTF-8 file) loses the other part to
    replacement characters before coverage compares anything, so the merge
    would seem to hold everything. Returns ``{"lines", "chars", "first_line"}``
    of such lines (``chars`` 0: none).
    """
    found = {"lines": 0, "chars": 0, "first_line": None}
    if not encoding or not encoding.endswith(LOSSY_SUFFIX):
        return found
    used = encoding[:-len(LOSSY_SUFFIX)]
    if used.startswith("utf-16"):
        return found
    others = [name for name in ("utf-8", "cp949") if not used.startswith(name)]
    raw = quarantine_review._read_raw(path, MAX_SOURCE_BYTES)
    for number, line in enumerate(raw.split(b"\n"), start=1):
        decoded = line.decode(used, errors="replace")
        replaced = decoded.count(REPLACEMENT)
        body = "".join(decoded.split())
        if not replaced or replaced < len(body) * RECOVERABLE_REPLACED_SHARE:
            continue
        for other in others:
            try:
                text = "".join(line.decode(other, errors="strict").split())
            except UnicodeDecodeError:
                continue
            hangul = sum("\uac00" <= char <= "\ud7a3" for char in text)
            if len(text) >= RECOVERABLE_MIN_CHARS and hangul >= len(text) * RECOVERABLE_HANGUL_SHARE:
                found["lines"] += 1
                found["chars"] += len(text)
                found["first_line"] = found["first_line"] or number
                break
    return found


def _source(conn, file_id, raw_sha256, *, allow_held=False):
    """(row, text, encoding, held_operation_id) for one original.

    An original is an active house TXT, or (``allow_held``) a quarantined
    copy that stage 2 held for a merge or a file held in the review queue
    (warning) whose relation stage 2 is merging.
    """
    row = _file_row(conn, file_id)
    if row is None:
        raise QuarantineReviewError(f"{file_id}: unknown file")
    held = None
    queued = allow_held and row["active"] and row["source"] == "queue"
    if not (row["active"] and row["source"] == "house") and not queued:
        held = _held_operation(conn, file_id) if allow_held else None
        if held is None:
            raise QuarantineReviewError(f"{file_id}: not an active house file")
    if not row["canonical_path"].lower().endswith(".txt"):
        raise QuarantineReviewError(f"{file_id}: merges support TXT only")
    if row["fp_raw_sha256"] and row["fp_raw_sha256"] != raw_sha256:
        raise QuarantineReviewError(f"{file_id}: fingerprint differs from the manifest SHA")
    text, encoding = _read_exact(row["canonical_path"], row["fp_encoding"], raw_sha256, file_id)
    if held is None:
        evidence = inspect_regular_file(row["canonical_path"])
        if (evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns) != (
                row["dev"], row["ino"], row["size"], row["mtime_ns"]):
            raise QuarantineReviewError(f"{file_id}: file identity differs from the DB")
    return row, text, encoding, held


def _at_line_start(text, offset):
    # Right after a leading byte order mark is the first line's start too.
    return (offset in (0, len(text)) or text[offset - 1] == "\n"
            or (offset == 1 and text.startswith(BOM)))


def _probe_absence(inserted, haystack):
    """Share of 100-char probes of an insertion that ``haystack`` does not contain."""
    folded = _normalized(inserted)
    if len(folded) <= PROBE_CHARS:
        return 0.0, 0
    step = max(1, (len(folded) - PROBE_CHARS) // 12)
    probes = [folded[i:i + PROBE_CHARS] for i in range(0, len(folded) - PROBE_CHARS, step)][:13]
    absent = sum(1 for probe in probes if probe not in haystack)
    return absent / len(probes), len(probes)


def _validate_manifest(manifest):
    if manifest.get("kind") != "merge_manifest":
        raise QuarantineReviewError("manifest kind must be 'merge_manifest'")
    base = manifest.get("base") or {}
    insertions = manifest.get("insertions")
    if not base.get("file_id") or not base.get("raw_sha256"):
        raise QuarantineReviewError("manifest base needs file_id and raw_sha256")
    removals = manifest.get("removals") or []
    if not isinstance(insertions, list) or not isinstance(removals, list) or not (insertions or removals):
        raise QuarantineReviewError("manifest needs at least one insertion or removal")
    previous_end = -1
    for entry in removals:
        holder = entry.get("held_by") or {} if isinstance(entry, dict) else {}
        start, end = (entry.get("start"), entry.get("end")) if isinstance(entry, dict) else (None, None)
        if type(start) is not int or type(end) is not int or not 0 <= start < end or start < previous_end:
            raise QuarantineReviewError("removals must be ascending, non-overlapping [start, end) offsets")
        if not holder.get("file_id") or not holder.get("raw_sha256") or holder["file_id"] == base["file_id"]:
            raise QuarantineReviewError("each removal names the other house file that holds its text (held_by)")
        if not str(entry.get("reason") or "").strip():
            raise QuarantineReviewError("each removal needs a reason")
        previous_end = end
    positions = [entry.get("insert_at") for entry in insertions]
    if any(type(p) is not int or p < 0 for p in positions) or positions != sorted(positions) \
            or len(set(positions)) != len(positions):
        raise QuarantineReviewError("insertion points must be distinct, ascending offsets")
    for entry in insertions:
        donor = entry.get("donor") or {}
        if not donor.get("file_id") or not donor.get("raw_sha256") or donor["file_id"] == base["file_id"]:
            raise QuarantineReviewError("each insertion needs a donor other than the base")
        spans = entry.get("spans")
        if not isinstance(spans, list) or not spans or any(
                not isinstance(s, list) or len(s) != 2 or type(s[0]) is not int or type(s[1]) is not int
                or not 0 <= s[0] < s[1] for s in spans):
            raise QuarantineReviewError("donor spans must be [start, end) offset pairs")
        if not str(entry.get("reason") or "").strip():
            raise QuarantineReviewError("each insertion needs a reason")


def _assessment_problems(conn, manifest, assessment_ids=None):
    """Every base/donor pair's latest opinion must be merge_needed on these bytes.

    The most recent non-legacy opinion on the pair counts, whichever stage
    gave it (a sweep file-pair verdict, or a stage-2 verdict on a held
    quarantine), under that stage's current policy major. An older
    merge_needed that a later read replaced never authorizes a merge.
    """
    import policy_manifest

    majors = {"file_pair": policy_manifest.judgment_major(policy_manifest.SWEEP_JUDGMENT_VERSION),
              "quarantine_op": quarantine_review.policy_major(quarantine_review.POLICY_VERSION)}
    base = manifest["base"]
    problems = []
    for donor in sorted({(e["donor"]["file_id"], e["donor"]["raw_sha256"]) for e in manifest["insertions"]}):
        expected = {base["file_id"]: base["raw_sha256"], donor[0]: donor[1]}
        row = conn.execute(
            "SELECT * FROM ai_assessments WHERE legacy_route IS NULL AND verdict != 'legacy_route' "
            "AND subject_kind IN ('file_pair', 'quarantine_op') "
            "AND ((left_file_id = ? AND right_file_id = ?) OR (left_file_id = ? AND right_file_id = ?)) "
            "ORDER BY assessment_id DESC LIMIT 1",
            (base["file_id"], donor[0], donor[0], base["file_id"]),
        ).fetchone()
        if row is None or row["verdict"] != "merge_needed":
            problems.append(f"latest_verdict_not_merge_needed:{donor[0]}")
            continue
        if {row["left_file_id"]: row["left_raw_sha256"], row["right_file_id"]: row["right_raw_sha256"]} != expected:
            problems.append(f"merge_verdict_on_other_bytes:{donor[0]}")
            continue
        major = (policy_manifest.judgment_major(row["policy_version"]) if row["subject_kind"] == "file_pair"
                 else quarantine_review.policy_major(row["policy_version"]))
        if major != majors[row["subject_kind"]]:
            problems.append(f"merge_verdict_from_old_policy:{donor[0]}")
        elif assessment_ids is not None:
            assessment_ids.append(row["assessment_id"])
    return problems


def _compose_texts(manifest, base_text, donor_texts, holder_texts=None):
    """Candidate text, segments and checks from decoded texts (pure).

    Removals cut whole lines of the base whose text another house file holds
    (``held_by``); with ``holder_texts`` each is proved: every line of it is
    in that file, in order (revisions allowed, as for a merge original).
    """
    insertions = manifest["insertions"]
    removals = manifest.get("removals") or []
    if insertions and insertions[0]["insert_at"] == 0 and base_text.startswith(BOM):
        raise QuarantineReviewError("insertion 0: would land before the base's byte order mark")
    for number, entry in enumerate(removals):
        start, end = entry["start"], entry["end"]
        if end > len(base_text) or not (_at_line_start(base_text, start) and _at_line_start(base_text, end)):
            raise QuarantineReviewError(f"removal {number}: not whole lines of the base")
        if start == 0 and base_text.startswith(BOM):
            raise QuarantineReviewError(f"removal {number}: would remove the base's byte order mark")
        if any(start < e["insert_at"] < end for e in insertions):
            raise QuarantineReviewError(f"removal {number}: an insertion lands inside it")
    appends_at_end = bool(insertions) and insertions[-1]["insert_at"] == len(base_text)
    join_newline = bool(insertions) and bool(insertions[-1].get("join_newline"))
    if any(e.get("join_newline") for e in insertions[:-1]) or (join_newline and not appends_at_end):
        raise QuarantineReviewError("join_newline is only for an insertion appended after the base's end")
    if appends_at_end and base_text and not base_text.endswith("\n") and not join_newline:
        raise QuarantineReviewError("cannot append after a base that does not end with a newline "
                                    "(set join_newline to add one line break)")
    if join_newline and (not base_text or base_text.endswith("\n")):
        raise QuarantineReviewError("join_newline is only for a base that does not end with a newline")
    seen_normalized = [_normalized(base_text)]
    parts, segments, checks = [], [], []
    cursor = out = 0
    used_spans = {}
    # Base order; at one offset an insertion goes before a removal starting there.
    events = sorted([(e["insert_at"], 0, i) for i, e in enumerate(insertions)]
                    + [(r["start"], 1, j) for j, r in enumerate(removals)])
    for position, event_kind, index in events:
        if event_kind == 1:
            removal = removals[index]
            piece = base_text[cursor:position]
            parts.append(piece)
            segments.append({"kind": "base", "file_id": manifest["base"]["file_id"],
                             "source_range": [cursor, position], "output_range": [out, out + len(piece)],
                             "text_sha256": _sha(piece.encode("utf-8"))})
            out += len(piece)
            removed = base_text[removal["start"]:removal["end"]]
            if len(_normalized(removed)) < MIN_INSERT_CHARS:
                raise QuarantineReviewError(f"removal {index}: shorter than {MIN_INSERT_CHARS} normalized chars "
                                            "(name a disposable span instead)")
            check = {"removal": index, "normalized_chars": len(_normalized(removed)),
                     "held_by": removal["held_by"]["file_id"], "reason": removal["reason"]}
            if holder_texts is not None:
                held = _coverage(removed, holder_texts[removal["held_by"]["file_id"]])
                if not held["covered"] or held["revision_chars"] > held["source_chars"] * MAX_REVISION_SHARE:
                    raise QuarantineReviewError(
                        f"removal {index}: the holder does not hold this text ({held['missing_chars']} chars missing)")
                check["held_coverage"] = held
            checks.append(check)
            segments.append({"kind": "removed", "removal": index, "file_id": manifest["base"]["file_id"],
                             "source_range": [removal["start"], removal["end"]], "output_range": [out, out],
                             "text_sha256": _sha(removed.encode("utf-8"))})
            cursor = removal["end"]
            continue
        entry = insertions[index]
        at = entry["insert_at"]
        final = index == len(insertions) - 1 and at == len(base_text)
        if at > len(base_text) or not _at_line_start(base_text, at) or at < cursor:
            raise QuarantineReviewError(f"insertion {index}: point is not a base line boundary")
        anchor = entry.get("anchor_before")
        if anchor is not None and base_text[max(0, at - len(anchor)):at] != anchor:
            raise QuarantineReviewError(f"insertion {index}: base anchor does not match")
        piece = base_text[cursor:at]
        parts.append(piece)
        segments.append({"kind": "base", "file_id": manifest["base"]["file_id"], "source_range": [cursor, at],
                         "output_range": [out, out + len(piece)], "text_sha256": _sha(piece.encode("utf-8"))})
        out += len(piece)
        if final and join_newline:
            parts.append("\n")
            segments.append({"kind": "join", "text": "\\n", "output_range": [out, out + 1]})
            out += 1
        donor_id = entry["donor"]["file_id"]
        donor_text = donor_texts[donor_id]
        inserted = []
        for number, (start, end) in enumerate(entry["spans"]):
            last_span = number == len(entry["spans"]) - 1
            if end > len(donor_text):
                raise QuarantineReviewError(f"insertion {index}: donor span beyond the text")
            if not (_at_line_start(donor_text, start) and _at_line_start(donor_text, end)):
                raise QuarantineReviewError(f"insertion {index}: donor span is not whole lines")
            if start == 0 and donor_text.startswith("﻿"):
                raise QuarantineReviewError(f"insertion {index}: donor span includes the byte order mark")
            span = donor_text[start:end]
            if not span.endswith("\n") and not (final and last_span):
                # A span ending at a file end without a newline would glue its
                # last line to whatever follows it.
                raise QuarantineReviewError(f"insertion {index}: span {number} ends without a newline before more text")
            for other in used_spans.get(donor_id, ()):
                if start < other[1] and other[0] < end:
                    raise QuarantineReviewError(f"insertion {index}: donor span used twice")
            used_spans.setdefault(donor_id, []).append((start, end))
            parts.append(span)
            inserted.append(span)
            segments.append({"kind": "insert", "insertion": index, "file_id": donor_id,
                             "source_range": [start, end], "output_range": [out, out + len(span)],
                             "text_sha256": _sha(span.encode("utf-8"))})
            out += len(span)
        added = "".join(inserted)
        if len(_normalized(added)) < MIN_INSERT_CHARS:
            raise QuarantineReviewError(f"insertion {index}: shorter than {MIN_INSERT_CHARS} normalized chars")
        # What the candidate already holds: the base plus earlier insertions,
        # so the same passage taken from two donors is refused as a repeat.
        absent, probes = _probe_absence(added, "\n".join(seen_normalized))
        if absent < 0.5:
            raise QuarantineReviewError(
                f"insertion {index}: most of it is already in the base or an earlier insertion (repeat risk)")
        seen_normalized.append(_normalized(added))
        checks.append({"insertion": index, "normalized_chars": len(_normalized(added)),
                       "probe_count": probes, "probe_absent_share": round(absent, 3),
                       "appends_after_base_end": at == len(base_text), "reason": entry["reason"]})
        cursor = at
    tail = base_text[cursor:]
    parts.append(tail)
    segments.append({"kind": "base", "file_id": manifest["base"]["file_id"],
                     "source_range": [cursor, len(base_text)], "output_range": [out, out + len(tail)],
                     "text_sha256": _sha(tail.encode("utf-8"))})
    candidate = "".join(parts)
    rebuilt_base = "".join(candidate[s["output_range"][0]:s["output_range"][1]] if s["kind"] == "base"
                           else base_text[s["source_range"][0]:s["source_range"][1]]
                           for s in segments if s["kind"] in ("base", "removed"))
    if rebuilt_base != base_text:
        raise QuarantineReviewError("base is not reconstructed exactly")
    return candidate, segments, checks


def _held_lines(manifest, base_text):
    """1-based line numbers of the base that removals cut (text held elsewhere)."""
    lines = set()
    for removal in manifest.get("removals") or ():
        first = _line_number(base_text, removal["start"])
        last = len(base_text[:removal["end"]].splitlines())
        lines.update(range(first, last + 1))
    return lines


def _line_number(text, offset):
    """1-based line of a line-start offset (a leading BOM is not a line, Pro C13)."""
    prefix = text[:offset]
    if prefix == BOM:
        prefix = ""
    return len(prefix.splitlines()) + 1


def _holders(manifest):
    return {r["held_by"]["file_id"]: r["held_by"]["raw_sha256"] for r in manifest.get("removals") or ()}


def _compose(conn, manifest, *, allow_held=False):
    """Candidate and the sources it was made from; raises on any manifest error."""
    _validate_manifest(manifest)
    base_row, base_text, base_encoding, base_held = _source(
        conn, manifest["base"]["file_id"], manifest["base"]["raw_sha256"], allow_held=allow_held)
    sources = {base_row["file_id"]: (base_row, base_text, base_encoding, base_held)}
    for entry in manifest["insertions"]:
        donor = entry["donor"]
        if donor["file_id"] not in sources:
            sources[donor["file_id"]] = _source(conn, donor["file_id"], donor["raw_sha256"], allow_held=allow_held)
        elif sources[donor["file_id"]][0]["fp_raw_sha256"] not in (None, donor["raw_sha256"]):
            raise QuarantineReviewError(f"{donor['file_id']}: donor SHA differs between insertions")
    holder_texts = {}
    for file_id, sha in _holders(manifest).items():
        if file_id in sources:
            raise QuarantineReviewError(f"{file_id}: a removal's holder cannot be an original of this merge")
        holder_texts[file_id] = _source(conn, file_id, sha)[1]      # an active house file, these bytes
    candidate, segments, checks = _compose_texts(
        manifest, base_text, {fid: value[1] for fid, value in sources.items()}, holder_texts)
    return candidate, segments, checks, sources


def _tokens(text):
    """(line number, normalized token) for every non-empty physical line."""
    lines = text.splitlines()
    if lines:
        lines[0] = lines[0].lstrip("﻿")
    found = []
    for number, line in enumerate(lines, start=1):
        token = _normalized(line)
        if token:
            found.append((number, token))
    return found


def _chain_pairs(source, target):
    """Heaviest in-order chain of equal lines: [(source index, target index)].

    Every target occurrence of a line is a candidate position (callers leave
    out frequent lines), weighted by line length, as in the content map.
    """
    occurrences = {}
    for position, token in enumerate(target):
        occurrences.setdefault(token, []).append(position)
    size = len(target)
    tree_value, tree_node = [0] * (size + 1), [-1] * (size + 1)
    nodes = []   # (source index, target position, previous node)

    def query(limit):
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

    best_total, best_node = 0, -1
    for index, token in enumerate(source):
        for position in reversed(occurrences.get(token, ())):   # descending: one use per source line
            value, previous = query(position)
            value += len(token)
            nodes.append((index, position, previous))
            update(position, value, len(nodes) - 1)
            if value > best_total:
                best_total, best_node = value, len(nodes) - 1
    pairs = []
    while best_node != -1:
        index, position, best_node = nodes[best_node]
        pairs.append((index, position))
    return pairs[::-1]


def _similar(left, right):
    from difflib import SequenceMatcher

    matcher = SequenceMatcher(None, left, right, autojunk=False)
    return (matcher.real_quick_ratio() >= REVISION_LINE_RATIO and matcher.quick_ratio() >= REVISION_LINE_RATIO
            and matcher.ratio() >= REVISION_LINE_RATIO)


def _explained(gap_tokens, window):
    """Gap lines with a similar candidate line, matched in order (revisions)."""
    explained, cursor = [], 0
    for token in gap_tokens:
        hit = next((j for j in range(cursor, min(len(window), cursor + REVISION_LOOKAHEAD))
                    if _similar(token, window[j])), None)
        explained.append(hit is not None)
        if hit is not None:
            cursor = hit + 1
    return explained


def _coverage(source_text, candidate_text, disposable_lines=frozenset(), missing=None, held_lines=frozenset()):
    """Is every line of the original in the candidate, in order?

    Lines sit on the heaviest in-order chain of equal lines; a line repeated
    more than ``FREQUENT_LINE_OCCURRENCES`` times in the candidate stays out
    of the chain and is matched by count within the candidate stretch
    between the same chain anchors (a bounded chain once missed the 9th
    repeat of a short line even in the base itself). A repeated line with no
    copy left in its stretch joins that stretch's gap, so a missing passage
    is measured as one run whatever its lines are.

    Lines the join review named disposable are waived; ``disposable_lines``
    is a set, or {line: kind}. A ``duplicate`` line is waived only when the
    candidate holds at least as many copies of it as the original (the
    claim that the text is elsewhere in the merge is checked, not trusted).
    Each remaining gap is checked for revision-level differences
    (2026-12-04 user decision): a gap line with a similar candidate line
    between the same anchors, or a gap whose unexplained rest is short, is a
    revision (``revision_chars``), not a missing passage.

    ``missing``, a list, receives the line numbers (1-based, as in
    disposable spans) of the lines counted missing. ``held_lines`` are lines
    a removal cut because another house file holds them (``held_chars``).
    """
    from collections import Counter

    source = _tokens(source_text)
    target = _tokens(candidate_text)
    target_tokens = [token for _n, token in target]
    target_count = Counter(target_tokens)
    kinds = disposable_lines if isinstance(disposable_lines, dict) else dict.fromkeys(disposable_lines, "")
    source_count = Counter(token for _n, token in source)
    waived = {number for number, kind in kinds.items() if kind != "duplicate"}
    waived |= {number for number, token in source
               if kinds.get(number) == "duplicate" and target_count[token] >= source_count[token]}
    frequent = {token for token, count in target_count.items()
                if count > FREQUENT_LINE_OCCURRENCES and len(token) <= FREQUENT_LINE_MAX_CHARS}
    src_index = [i for i, (_n, token) in enumerate(source) if token not in frequent]
    tgt_index = [j for j, token in enumerate(target_tokens) if token not in frequent]
    matched = {src_index[a]: tgt_index[b] for a, b in _chain_pairs(
        [source[i][1] for i in src_index], [target_tokens[j] for j in tgt_index])}
    missing_lines = missing_chars = waived_chars = revision_chars = held_chars = frequent_chars = 0
    first_missing = None

    def close_gap(gap, window):
        nonlocal missing_lines, missing_chars, revision_chars, first_missing
        if not gap:
            return
        explained = _explained([token for _n, token in gap], window)
        rest = [(number, token) for (number, token), hit in zip(gap, explained) if not hit]
        if sum(len(token) for _n, token in rest) < REVISION_GAP_CHARS:
            revision_chars += sum(len(token) for _n, token in gap)
        else:
            revision_chars += sum(len(token) for (_n, token), hit in zip(gap, explained) if hit)
            missing_lines += len(rest)
            missing_chars += sum(len(token) for _n, token in rest)
            if missing is not None:
                missing.extend(number for number, _token in rest)
            first_missing = rest[0][0] if first_missing is None else first_missing

    # Walk the stretches between chain anchors: each holds the source lines
    # after one matched line and the candidate lines after its match.
    stretch, previous_target = [], -1

    def close_stretch(next_target):
        nonlocal frequent_chars
        window = target_tokens[previous_target + 1:next_target]
        copies = Counter(token for token in window if token in frequent)
        gap = []
        for number, token in stretch:
            if token in frequent and copies[token] > 0:
                copies[token] -= 1
                frequent_chars += len(token)
            else:
                gap.append((number, token))
        close_gap(gap, window)
        stretch.clear()

    for index, (number, token) in enumerate(source):
        if index in matched:
            close_stretch(matched[index])
            previous_target = matched[index]
        elif number in held_lines:
            held_chars += len(token)
        elif number in waived:
            waived_chars += len(token)
        else:
            stretch.append((number, token))
    close_stretch(len(target_tokens))
    total = sum(len(token) for _n, token in source)
    return {"source_lines": len(source), "source_chars": total, "missing_lines": missing_lines,
            "missing_chars": missing_chars, "first_missing_line": first_missing,
            "waived_chars": waived_chars, "revision_chars": revision_chars,
            "frequent_chars": frequent_chars, "held_chars": held_chars, "covered": missing_lines == 0}


def _disposable_lines(review, expected_shas):
    """{file_id: {line number: kind}} from the join review, validated."""
    result = {}
    for span in review.get("disposable_spans") or ():
        file_id = span.get("file_id")
        if file_id not in expected_shas:
            raise QuarantineReviewError("disposable span names a file outside this merge")
        if span.get("raw_sha256") != expected_shas[file_id]:
            raise QuarantineReviewError(f"{file_id}: disposable span is about other bytes")
        if span.get("kind") not in DISPOSABLE_KINDS or not str(span.get("reason") or "").strip():
            raise QuarantineReviewError(f"{file_id}: disposable span needs a kind {sorted(DISPOSABLE_KINDS)} and a reason")
        lines = span.get("lines")
        if not isinstance(lines, list) or len(lines) != 2 or not 1 <= lines[0] <= lines[1]:
            raise QuarantineReviewError(f"{file_id}: disposable span lines must be [first, last] (1-based)")
        result.setdefault(file_id, {}).update(dict.fromkeys(range(lines[0], lines[1] + 1), span["kind"]))
    return result


def _coverage_problem(cov):
    """Why a coverage result does not prove an original is in a copy (None: it does)."""
    if not cov["covered"]:
        return "not_fully_covered"
    if cov["waived_chars"] > cov["source_chars"] * MAX_DISPOSABLE_SHARE:
        return "too_much_waived"
    if cov["revision_chars"] > cov["source_chars"] * MAX_REVISION_SHARE:
        return "too_much_revision"
    return None


def proof_dir(state_db):
    return Path(state_db).resolve().parent / PROOF_DIR_NAME


def _proof_payload(report, review):
    expected = {fid: info["raw_sha256"] for fid, info in report["sources"].items()}
    _disposable_lines(review, expected)     # validated here, re-read at purge
    return {
        "kind": "merge_proof", "tool_version": TOOL_VERSION,
        "candidate_sha256": report["candidate_sha256"],
        "manifest_sha256": report["manifest_sha256"], "manifest": report["manifest"],
        "sources": {fid: {"raw_sha256": info["raw_sha256"], "encoding": info["encoding"]}
                    for fid, info in sorted(report["sources"].items())},
        "disposable_spans": review.get("disposable_spans") or [],
        "review_reason": review["reason"],
    }


def record_proof(state_db, report, review):
    """Keep what an adoption proved, so purge can prove it again (write once).

    The proof names the originals' bytes and encodings, the manifest (with
    its removals and their holders) and the spans the join review waived.
    """
    if review.get("kind") != "merge_join_review" or review.get("accepted") is not True \
            or review.get("candidate_sha256") != report["candidate_sha256"]:
        raise QuarantineReviewError("an accepted merge_join_review of this candidate is required")
    if _canonical(report["manifest"]) != report["manifest_sha256"]:
        raise QuarantineReviewError("build report manifest was edited")
    payload = _proof_payload(report, review)
    directory = proof_dir(state_db)
    ensure_directory_nofollow(directory, mode=0o700)
    path = directory / f"{report['candidate_sha256']}.json"
    try:
        _write_new(path, (json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode())
    except FileExistsError:
        if _load(path) != payload:
            raise QuarantineReviewError("another merge proof already exists for this candidate") from None
    return path


def record_adopted_proof(state_db, build_path, review_path):
    """Backfill the proof of a merge adopted before proofs were kept."""
    report, review = _load(build_path), _load(review_path)
    if report.get("kind") != "merge_build":
        raise QuarantineReviewError("build report kind must be 'merge_build'")
    reason = MERGE_REASON_PREFIX + report["candidate_sha256"][:16]
    conn = quarantine_review.open_readonly(state_db)
    try:
        adopted = conn.execute("SELECT COUNT(*) FROM quarantine_item_events WHERE reason = ?",
                               (reason,)).fetchone()[0]
    finally:
        conn.close()
    if not adopted:
        raise QuarantineReviewError("no quarantine was made for this candidate's adoption")
    path = record_proof(state_db, report, review)
    return {"kind": "merge_proof_record", "candidate_sha256": report["candidate_sha256"],
            "proof_path": str(path), "quarantine_events": adopted}


def _proof_paths(state_db, prefix):
    directory = proof_dir(state_db)
    if not directory.is_dir():
        return [], []
    names = sorted(path.name for path in directory.iterdir())
    proofs = [directory / n for n in names if re.fullmatch(prefix + r"[0-9a-f]{%d}\.json" % (64 - len(prefix)), n)]
    return proofs, directory


def _load_proof(state_db, reason_or_candidate):
    """The adoption proof of a candidate (a reason or a candidate SHA/prefix), or None."""
    value = str(reason_or_candidate)
    prefix = value[len(MERGE_REASON_PREFIX):] if value.startswith(MERGE_REASON_PREFIX) else value
    if not re.fullmatch(r"[0-9a-f]{16,64}", prefix):
        return None
    paths, _directory = _proof_paths(state_db, prefix)
    if len(paths) != 1:
        return None
    proof = _load(paths[0])
    if proof.get("kind") != "merge_proof" or paths[0].name != f"{proof.get('candidate_sha256')}.json" \
            or _canonical(proof.get("manifest")) != proof.get("manifest_sha256"):
        raise QuarantineReviewError("merge proof is malformed")
    return proof


def _amendment_sha(candidate_sha256, proof_sha256, spans, reason):
    return _canonical({"candidate_sha256": candidate_sha256, "proof_sha256": proof_sha256,
                       "disposable_spans": spans, "reason": reason})


def _amendments(state_db, proof):
    """Approved amendments of a proof, validated (each adds disposable spans)."""
    directory = proof_dir(state_db)
    candidate = proof["candidate_sha256"]
    proof_sha = _canonical(proof)
    result = []
    for path in sorted(directory.glob(f"{candidate}.amend-*.json")):
        amendment = _load(path)
        if amendment.get("kind") != "merge_proof_amendment" or amendment.get("candidate_sha256") != candidate \
                or amendment.get("proof_sha256") != proof_sha \
                or amendment.get("plan_sha256") != _amendment_sha(
                    candidate, proof_sha, amendment.get("disposable_spans"), amendment.get("reason")) \
                or path.name != f"{candidate}.amend-{amendment['plan_sha256'][:16]}.json":
            raise QuarantineReviewError(f"merge proof amendment is malformed: {path.name}")
        result.append(amendment)
    return result


def _proof_disposable(proof, amendments):
    """{file_id: {line: kind}} of the join review's spans, then each amendment's."""
    spans = list(proof["disposable_spans"])
    for amendment in amendments:
        spans += amendment["disposable_spans"]
    return _disposable_lines({"disposable_spans": spans},
                             {fid: s["raw_sha256"] for fid, s in proof["sources"].items()})


def _reprove(conn, proof, disposable, *, file_id, quarantine_path, keep_file_id, missing=None):
    """(problems, coverage, original text, keep text) for one quarantined merge original."""
    row, keep = _file_row(conn, file_id), _file_row(conn, keep_file_id) if keep_file_id else None
    source = proof["sources"].get(file_id)
    if source is None or row is None or row["fp_raw_sha256"] != source["raw_sha256"]:
        return ["merge_proof_other_bytes"], None, None, None
    if keep is None or not keep["active"] or keep["source"] != "house" or not keep["fp_raw_sha256"]:
        return ["merge_keep_not_in_house"], None, None, None
    try:
        text, _ = _read_exact(quarantine_path, source["encoding"], source["raw_sha256"], file_id)
        keep_text, _ = _read_exact(keep["canonical_path"], keep["fp_encoding"], keep["fp_raw_sha256"],
                                   keep_file_id)
    except (QuarantineReviewError, OSError, RuntimeError):
        return ["merge_proof_unreadable"], None, None, None
    manifest, problems, held_lines = proof["manifest"], [], frozenset()
    if file_id == manifest["base"]["file_id"]:
        held_lines = _held_lines(manifest, text)
        for removal in manifest.get("removals") or ():
            holder = removal["held_by"]
            try:
                holder_text = _source(conn, holder["file_id"], holder["raw_sha256"])[1]
            except (QuarantineReviewError, OSError, RuntimeError):
                problems.append("merge_holder_changed")
                continue
            held = _coverage(text[removal["start"]:removal["end"]], holder_text)
            if not held["covered"] or held["revision_chars"] > held["source_chars"] * MAX_REVISION_SHARE:
                problems.append("merge_holder_lacks_text")
    coverage = _coverage(text, keep_text, disposable.get(file_id, {}), missing, held_lines=held_lines)
    problem = _coverage_problem(coverage)
    if problem:
        problems.append(f"merge_{problem}")
    try:
        if recoverable_damage(quarantine_path, source["encoding"])["chars"]:
            problems.append("merge_recoverable_damaged_text")
    except (QuarantineReviewError, OSError):
        problems.append("merge_proof_unreadable")
    return sorted(set(problems)), coverage, text, keep_text


def purge_problems(conn, state_db, reason, *, file_id, quarantine_path, keep_file_id):
    """Why a merge original in quarantine may not be purged (empty: proved again).

    Adoption proved the original's lines in the merged copy; a purge is final,
    so the proof is redone now against the file the item defers to, with the
    spans the join review waived (and approved amendments added), and every
    removal cut from the base is proved again in its holder, which must still
    be an active house file with the recorded bytes.
    """
    try:
        proof = _load_proof(state_db, reason)
        if proof is None:
            return ["merge_proof_missing"]
        disposable = _proof_disposable(proof, _amendments(state_db, proof))
    except QuarantineReviewError:
        return ["merge_proof_invalid"]
    return _reprove(conn, proof, disposable, file_id=file_id, quarantine_path=quarantine_path,
                    keep_file_id=keep_file_id)[0]


def amend_plan(state_db, candidate, request_path=None):
    """Read-only: re-prove a merge's quarantined originals, with an amendment request.

    Without a request it lists what each original still misses (the lines to
    read). A request ``{"kind": "merge_proof_amendment_request",
    "candidate_sha256", "reason", "disposable_spans": [...]}`` names more
    disposable spans (same form and kinds as a join review) on originals still
    in quarantine; it is applicable only when every original it names is then
    proved. Spans are only ever added.
    """
    import review_evidence

    proof = _load_proof(state_db, candidate)
    if proof is None:
        raise QuarantineReviewError("no adoption proof for this candidate (merge-record-proof first)")
    amendments = _amendments(state_db, proof)
    proof_sha = _canonical(proof)
    reason_key = MERGE_REASON_PREFIX + proof["candidate_sha256"][:16]
    request, spans, problems = None, [], []
    if request_path:
        request = _load(request_path)
        spans = request.get("disposable_spans")
        if request.get("kind") != "merge_proof_amendment_request" \
                or request.get("candidate_sha256") != proof["candidate_sha256"]:
            raise QuarantineReviewError("the request must be a merge_proof_amendment_request of this candidate")
        if not str(request.get("reason") or "").strip() or not isinstance(spans, list) or not spans:
            raise QuarantineReviewError("the request needs a reason and at least one disposable span")
        _disposable_lines({"disposable_spans": spans},
                          {fid: s["raw_sha256"] for fid, s in proof["sources"].items()})
    current = _proof_disposable(proof, amendments)
    amended = _proof_disposable(proof, amendments + ([{"disposable_spans": spans}] if spans else []))
    conn = quarantine_review.open_readonly(state_db)
    try:
        rows = conn.execute(
            "SELECT i.operation_id, o.file_id, o.quarantine_path, o.dest_path, "
            "COALESCE(i.current_keep_file_id, o.keep_file_id) AS keep_file_id FROM quarantine_items i "
            "JOIN operations o ON o.operation_id = i.operation_id "
            "WHERE i.state = 'cleared' AND i.state_reason = ? ORDER BY i.operation_id", (reason_key,)).fetchall()
        items = []
        for row in rows:
            path = row["quarantine_path"] or row["dest_path"]
            before = _reprove(conn, proof, current, file_id=row["file_id"], quarantine_path=path,
                              keep_file_id=row["keep_file_id"])
            missing = []
            after = _reprove(conn, proof, amended, file_id=row["file_id"], quarantine_path=path,
                             keep_file_id=row["keep_file_id"], missing=missing)
            keep = _file_row(conn, row["keep_file_id"])
            item = {"operation_id": row["operation_id"], "file_id": row["file_id"],
                    "raw_sha256": proof["sources"].get(row["file_id"], {}).get("raw_sha256"),
                    "keep_file_id": row["keep_file_id"], "keep_raw_sha256": keep["fp_raw_sha256"] if keep else None,
                    "problems": before[0], "coverage": before[1],
                    "amended_problems": after[0], "amended_coverage": after[1]}
            if missing and after[2] is not None:
                item["gaps"] = review_evidence.gap_ranges(after[2], missing, _normalized(after[3]))
            items.append(item)
    finally:
        conn.close()
    quarantined = {item["file_id"] for item in items}
    for span in spans:
        if span["file_id"] not in quarantined:
            problems.append(f"not_a_quarantined_original:{span['file_id']}")
    named = {span["file_id"] for span in spans}
    for item in items:
        if item["file_id"] in named and item["amended_problems"]:
            problems.append(f"still_not_proved:{item['file_id']}")
    plan = {
        "kind": "merge_proof_amendment_plan", "tool_version": TOOL_VERSION,
        "candidate_sha256": proof["candidate_sha256"], "proof_sha256": proof_sha,
        "amendments": len(amendments), "request_reason": request.get("reason") if request else None,
        "disposable_spans": spans, "items": items, "blocked_reasons": sorted(set(problems)),
        "action_count": 1 if spans else 0,
    }
    plan["amendment_sha256"] = _amendment_sha(proof["candidate_sha256"], proof_sha, spans, plan["request_reason"])
    plan["plan_sha256"] = _canonical({
        "amendment_sha256": plan["amendment_sha256"], "blocked_reasons": plan["blocked_reasons"],
        "items": [(i["operation_id"], i["file_id"], i["raw_sha256"], i["keep_file_id"], i["keep_raw_sha256"],
                   i["problems"], i["amended_problems"]) for i in items]})
    plan["apply_available"] = bool(spans) and not plan["blocked_reasons"]
    return plan


def amend_apply(state_db, plan_path, request_path, *, confirm_count, confirm_plan_sha256):
    """Write the approved amendment (write once) after re-planning it."""
    submitted = _load(plan_path)
    plan = amend_plan(state_db, submitted.get("candidate_sha256", ""), request_path)
    if plan["plan_sha256"] != submitted.get("plan_sha256") or plan["plan_sha256"] != confirm_plan_sha256 \
            or confirm_count != plan["action_count"]:
        raise QuarantineReviewError("amendment confirmation is stale; plan again")
    if not plan["apply_available"]:
        raise QuarantineReviewError("amendment plan is blocked: " + ",".join(plan["blocked_reasons"]))
    amendment = {
        "kind": "merge_proof_amendment", "tool_version": TOOL_VERSION,
        "candidate_sha256": plan["candidate_sha256"], "proof_sha256": plan["proof_sha256"],
        "disposable_spans": plan["disposable_spans"], "reason": plan["request_reason"],
        "plan_sha256": plan["amendment_sha256"], "approved_plan_sha256": plan["plan_sha256"],
    }
    path = proof_dir(state_db) / f"{plan['candidate_sha256']}.amend-{plan['amendment_sha256'][:16]}.json"
    _write_new(path, (json.dumps(amendment, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode())
    return {"kind": "merge_proof_amendment_result", "status": "succeeded", "amendment_path": str(path),
            "candidate_sha256": plan["candidate_sha256"],
            "proved": [i["file_id"] for i in plan["items"] if not i["amended_problems"]]}


def _lines_with_offsets(text):
    """(start, end, normalized) of every non-empty line, split on "\n" only.

    Offsets are those of the manifest (decoded text, original line endings),
    so every start is a line boundary in the sense of ``_at_line_start``.
    """
    found, position = [], 0
    for line in text.split("\n"):
        end = min(position + len(line) + 1, len(text))
        token = _normalized(line.lstrip(BOM) if position == 0 else line)
        if token:
            found.append((position, end, token))
        position = end
    return found


def suggest(state_db, base_file_id, donor_file_id):
    """A manifest from a line diff: the donor's missing blocks, in place (read-only).

    Every donor-only run of whole lines of at least ``MIN_INSERT_CHARS``
    normalized characters is inserted at the base line boundary where the
    diff places it, unless most of it is already in the base (moved text).
    Shorter one-side differences are revisions and are not inserted; the
    expected coverage shows what the plan would conclude.
    """
    from difflib import SequenceMatcher

    conn = quarantine_review.open_readonly(state_db)
    try:
        texts = {}
        for file_id in (base_file_id, donor_file_id):
            row = _file_row(conn, file_id)
            if row is None or not row["fp_raw_sha256"]:
                raise QuarantineReviewError(f"{file_id}: unknown file or no fingerprint")
            texts[file_id] = (row["fp_raw_sha256"],) + _source(conn, file_id, row["fp_raw_sha256"], allow_held=True)[1:2]
    finally:
        conn.close()
    (base_sha, base_text), (donor_sha, donor_text) = texts[base_file_id], texts[donor_file_id]
    base_lines, donor_lines = _lines_with_offsets(base_text), _lines_with_offsets(donor_text)
    matcher = SequenceMatcher(None, [t for _s, _e, t in base_lines], [t for _s, _e, t in donor_lines])
    seen = [_normalized(base_text)]
    spans_at, skipped = {}, {"short": 0, "revision": 0, "already_present": 0, "no_final_newline": 0}
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag not in ("insert", "replace"):
            continue
        donor_chars = sum(len(t) for _s, _e, t in donor_lines[j1:j2])
        if donor_chars < MIN_INSERT_CHARS:
            skipped["short"] += 1
            continue
        if tag == "replace":
            # The base has its own lines here. Revisions of them are not
            # inserted; a different passage goes after the base's own.
            explained = _explained([t for _s, _e, t in donor_lines[j1:j2]], [t for _s, _e, t in base_lines[i1:i2]])
            unexplained = sum(len(t) for (_s, _e, t), hit in zip(donor_lines[j1:j2], explained) if not hit)
            if unexplained < MIN_INSERT_CHARS:
                skipped["revision"] += 1
                continue
            # Edge lines that only revise base lines stay out of the block.
            hits = [k for k, hit in enumerate(explained) if not hit]
            j1, j2 = j1 + hits[0], j1 + hits[-1] + 1
        at = base_lines[i2][0] if i2 < len(base_lines) else len(base_text)
        start, end = donor_lines[j1][0], donor_lines[j2 - 1][1]
        # A byte order mark stays where it is: first in its own file.
        at = 1 if at == 0 and base_text.startswith(BOM) else at
        start = 1 if start == 0 and donor_text.startswith(BOM) else start
        block = donor_text[start:end]
        if not block.endswith("\n") and at != len(base_text):
            skipped["no_final_newline"] += 1
            continue
        absent, _probes = _probe_absence(block, "\n".join(seen))
        if absent < 0.5:
            skipped["already_present"] += 1
            continue
        seen.append(_normalized(block))
        spans_at.setdefault(at, []).append([start, end])
    if not spans_at:
        raise QuarantineReviewError("no donor block to insert: the copies differ only by revisions or moved text")
    insertions = [{"insert_at": at, "donor": {"file_id": donor_file_id, "raw_sha256": donor_sha},
                   "spans": spans, "reason": "donor-only block placed by a line diff (merge-suggest)"}
                  for at, spans in sorted(spans_at.items())]
    if insertions[-1]["insert_at"] == len(base_text) and base_text and not base_text.endswith("\n"):
        insertions[-1]["join_newline"] = True
    manifest = {"kind": "merge_manifest", "base": {"file_id": base_file_id, "raw_sha256": base_sha},
                "insertions": insertions}
    candidate, _segments, _checks = _compose_texts(manifest, base_text, {donor_file_id: donor_text})
    manifest["suggestion"] = {
        "tool_version": TOOL_VERSION, "inserted_chars": sum(e - s for i in insertions for s, e in i["spans"]),
        "skipped_blocks": skipped,
        "expected_coverage": {base_file_id: _coverage(base_text, candidate),
                              donor_file_id: _coverage(donor_text, candidate)},
    }
    return manifest


def _write_new(path, data: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


MERGED_SUFFIX = re.compile(r"^(?P<stem>.*) \[복구합본(?: (?P<number>\d+))?\]$")


def _merged_name(stem):
    """``<stem> [복구합본].txt``; a base that is already a merge gets the next number."""
    found = MERGED_SUFFIX.match(stem)
    if found:
        return f"{found['stem']} [복구합본 {int(found['number'] or 1) + 1}].txt"
    return f"{stem} [복구합본].txt"


def _destination(base_row, house_dir=None):
    """Beside a house base; for a held base, where intake would place it."""
    base_path = Path(base_row["canonical_path"])
    name = _merged_name(base_path.stem)
    if base_row["source"] == "house" and base_row["active"]:
        return base_path.with_name(name)
    if house_dir is None:
        raise QuarantineReviewError("a merge whose base is not in the house needs --house")
    from normalizer import get_chosung, normalize_filename, strip_trash_suffix

    clean = normalize_filename(strip_trash_suffix(name))
    return Path(house_dir).resolve() / get_chosung(clean[0]) / clean


def build(state_db, manifest_path, output_dir, *, house_dir=None):
    """Make and verify a candidate; writes two new files into a private directory."""
    manifest = _load(manifest_path)
    output_dir = Path(output_dir)
    if not output_dir.is_dir() or (output_dir.stat().st_mode & 0o077):
        raise QuarantineReviewError("output directory must exist and be private (0700)")
    conn = quarantine_review.open_readonly(state_db)
    try:
        candidate, segments, checks, sources = _compose(conn, manifest, allow_held=True)
        verdict_problems = _assessment_problems(conn, manifest)
    finally:
        conn.close()
    data = candidate.encode("utf-8")
    candidate_sha = _sha(data)
    candidate_path = output_dir / f"merge-{candidate_sha[:16]}.txt"
    _write_new(candidate_path, data)
    base_row = sources[manifest["base"]["file_id"]][0]
    report = {
        "kind": "merge_build", "tool_version": TOOL_VERSION,
        "manifest": manifest, "manifest_sha256": _canonical(manifest),
        "destination": str(_destination(base_row, house_dir)),
        # Provenance of the decoded text each offset refers to.
        "sources": {file_id: {"raw_sha256": manifest["base"]["raw_sha256"] if file_id == base_row["file_id"]
                              else next(e["donor"]["raw_sha256"] for e in manifest["insertions"]
                                        if e["donor"]["file_id"] == file_id),
                              "encoding": encoding, "bom": text.startswith("﻿"),
                              "replacement_chars": text.count(REPLACEMENT),
                              "held_operation_id": held}
                    for file_id, (row, text, encoding, held) in sources.items()},
        "candidate_path": str(candidate_path), "candidate_sha256": candidate_sha,
        "candidate_chars": len(candidate), "segments": segments, "insertions": checks,
        "candidate_replacement_chars": candidate.count(REPLACEMENT),
        "base_reconstructed_exactly": True, "insertions_source_exact": True,
        # Informational: the plan recomputes containment, with disposable spans.
        "coverage": {file_id: _coverage(text, candidate, held_lines=_held_lines(manifest, text)
                                        if file_id == manifest["base"]["file_id"] else frozenset())
                     for file_id, (_r, text, _e, _h) in sources.items()},
        "holders": _holders(manifest),
        "verdict_problems": verdict_problems,
    }
    report_path = output_dir / f"merge-{candidate_sha[:16]}.build.json"
    _write_new(report_path, (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode())
    return {**report, "report_path": str(report_path)}


def _adopted_file(conn, destination, candidate_sha):
    """The merged copy already in the house from an interrupted adoption, if any."""
    row = conn.execute(
        "SELECT * FROM files WHERE canonical_path = ? AND active = 1 AND source = 'house'",
        (str(destination),)).fetchone()
    if row is None:
        return None, None
    ingest = conn.execute(
        "SELECT operation_id FROM operations WHERE action = 'house_ingest' AND state = 'committed' "
        "AND file_id = ? ORDER BY operation_id DESC LIMIT 1", (row["file_id"],)).fetchone()
    try:
        current = inspect_regular_file(destination).sha256
    except (OSError, RuntimeError):
        return None, None
    if ingest is None or current != candidate_sha:
        return None, None
    return dict(row), ingest[0]


def _compose_from_history(conn, manifest, encodings):
    """Rebuild from wherever each original is now (house or quarantine).

    ``files.canonical_path`` is the current location of an active or a
    quarantined file; bytes are read no-follow and checked against the
    manifest SHA, and decoded with the encoding the build recorded.
    """
    expected = {manifest["base"]["file_id"]: manifest["base"]["raw_sha256"],
                **{e["donor"]["file_id"]: e["donor"]["raw_sha256"] for e in manifest["insertions"]}}
    texts = {}
    for file_id, sha in expected.items():
        row = conn.execute("SELECT canonical_path FROM files WHERE file_id = ?", (file_id,)).fetchone()
        if row is None:
            raise QuarantineReviewError(f"{file_id}: unknown file")
        texts[file_id], _ = _read_exact(row[0], encodings.get(file_id), sha, file_id)
    base_id = manifest["base"]["file_id"]
    candidate, _segments, _checks = _compose_texts(
        manifest, texts[base_id], {fid: text for fid, text in texts.items() if fid != base_id})
    return candidate, texts


def _merged_into(conn, file_id, merged_file_id):
    """The original is already out of the house, quarantined into the merged copy."""
    row = conn.execute(
        "SELECT o.operation_id FROM operations o JOIN files f ON f.file_id = o.file_id "
        "WHERE o.action = 'user_quarantine' AND o.state = 'committed' AND o.file_id = ? AND o.keep_file_id = ? "
        "AND f.active = 0 AND f.source = 'quarantine' AND o.purged_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM operations r WHERE r.parent_operation_id = o.operation_id "
        "                AND r.action = 'user_quarantine_restore' AND r.state = 'committed') "
        "ORDER BY o.operation_id DESC LIMIT 1", (file_id, merged_file_id)).fetchone()
    if row:
        return row[0]
    held = conn.execute(
        "SELECT i.operation_id FROM quarantine_items i JOIN operations o ON o.operation_id = i.operation_id "
        "WHERE o.file_id = ? AND i.state = 'cleared' AND i.current_keep_file_id = ? "
        "AND i.state_reason LIKE 'user_approval:merge:%' ORDER BY i.operation_id DESC LIMIT 1",
        (file_id, merged_file_id)).fetchone()
    return held[0] if held else None


def build_plan(state_db, build_path, review_path, *, temp_dir, house_dir=None, supersedes=()):
    """Read-only adoption list for one verified candidate.

    Containment of every original is recomputed here from the current bytes
    (never read back from the build report). An adoption interrupted after
    its intake (or after some originals were handled) is resumed: only the
    remaining originals are planned.
    """
    report = _load(build_path)
    review = _load(review_path)
    if report.get("kind") != "merge_build":
        raise QuarantineReviewError("build report kind must be 'merge_build'")
    if review.get("kind") != "merge_join_review" or review.get("accepted") is not True:
        raise QuarantineReviewError("an accepted merge_join_review is required")
    if review.get("candidate_sha256") != report["candidate_sha256"] or not str(review.get("reason") or "").strip():
        raise QuarantineReviewError("the join review must name this candidate and give a reason")
    manifest = report["manifest"]
    if _canonical(manifest) != report["manifest_sha256"]:
        raise QuarantineReviewError("build report manifest was edited")
    candidate_path = Path(report["candidate_path"])
    if inspect_regular_file(candidate_path).sha256 != report["candidate_sha256"]:
        raise QuarantineReviewError("candidate file differs from the build report")
    encodings = {fid: info["encoding"] for fid, info in report["sources"].items()}
    conn = quarantine_review.open_readonly(state_db)
    try:
        assessment_ids = []
        problems = _assessment_problems(conn, manifest, assessment_ids)
        cutoff = quarantine_pipeline.pipeline_cutoff(conn)
        destination = Path(report["destination"])
        adopted, _ingest_operation_id = _adopted_file(conn, destination, report["candidate_sha256"])
        rows, done, held = {}, [], {}
        if adopted is None:
            candidate, _segments, _checks, sources = _compose(conn, manifest, allow_held=True)
            texts = {fid: value[1] for fid, value in sources.items()}
            for fid, (row, _t, _e, held_op) in sources.items():
                rows[fid] = row
                if held_op:
                    held[fid] = held_op
            if str(_destination(rows[manifest["base"]["file_id"]], house_dir)) != str(destination):
                problems.append("destination_changed")
            if destination.exists() or destination.is_symlink() or conn.execute(
                    "SELECT 1 FROM files WHERE canonical_path = ?", (str(destination),)).fetchone():
                problems.append("destination_occupied")
        else:
            candidate, texts = _compose_from_history(conn, manifest, encodings)
            for file_id in texts:
                merged = _merged_into(conn, file_id, adopted["file_id"])
                if merged is not None:
                    done.append({"file_id": file_id, "operation_id": merged})
                    continue
                row = _file_row(conn, file_id)
                if row and row["active"] and row["source"] in ("house", "queue"):
                    rows[file_id] = row
                elif row and _held_operation(conn, file_id):
                    rows[file_id] = row
                    held[file_id] = _held_operation(conn, file_id)
                else:
                    problems.append(f"source_moved:{file_id}")
        source_ids = sorted(texts)
        for file_id, sha in _holders(manifest).items():
            try:
                _source(conn, file_id, sha)       # still an active house file with these bytes
            except QuarantineReviewError:
                problems.append(f"holder_changed:{file_id}")
        # The same keep-apart check as a review batch (files or their
        # variants, a person's at any time in the restore flow): a person's
        # is never overturned, and another's only by a batch that names it
        # in ``supersedes`` (Pro C5).
        supersedes = sorted({int(decision_id) for decision_id in supersedes})
        between = set()
        for index, left in enumerate(source_ids):
            for right in source_ids[index + 1:]:
                human_ids, other_ids = representative_handover.decisions_between(conn, left, right)
                if human_ids:
                    problems.append("human_relation_between_sources")
                between.update(other_ids)
        if sorted(between - set(supersedes)):
            problems.append("decision_between_sources:" + ",".join(map(str, sorted(between - set(supersedes)))))
        if sorted(set(supersedes) - between):
            problems.append("supersedes_not_between_sources:" + ",".join(map(str, sorted(set(supersedes) - between))))
        human = set()
        for decision in conn.execute(
            "SELECT decision_id, left_file_id, right_file_id, evidence_json FROM decisions WHERE active = 1"
        ):
            if representative_handover.is_person_decision(decision, cutoff):
                for fid in (decision["left_file_id"], decision["right_file_id"]):
                    if fid in rows:
                        human.add(fid)
        undisposed_keeps = {}
        for row in conn.execute(
            "SELECT o.operation_id, o.keep_file_id, i.current_keep_file_id FROM quarantine_items i "
            "JOIN operations o ON o.operation_id = i.operation_id WHERE i.state NOT IN ('purged', 'restored')"
        ):
            for fid in {row["keep_file_id"], row["current_keep_file_id"]} - {None}:
                undisposed_keeps.setdefault(fid, set()).add(row["operation_id"])
    finally:
        conn.close()
    if _sha(candidate.encode("utf-8")) != report["candidate_sha256"]:
        problems.append("candidate_not_reproducible")
    disposable = _disposable_lines(review, {fid: info["raw_sha256"] for fid, info in report["sources"].items()})
    base_id = manifest["base"]["file_id"]
    coverage = {fid: _coverage(texts[fid], candidate, disposable.get(fid, set()),
                               held_lines=_held_lines(manifest, texts[fid]) if fid == base_id else frozenset())
                for fid in source_ids}
    held_ops = set(held.values())
    reasons_of = {}
    for file_id, row in sorted(rows.items()):
        reasons = []
        problem = _coverage_problem(coverage[file_id])
        if problem:
            reasons.append(problem)
        if encodings.get(file_id, "").endswith(LOSSY_SUFFIX) and \
                recoverable_damage(row["canonical_path"], encodings[file_id])["chars"]:
            reasons.append("recoverable_damaged_text")
        if file_id in human:
            reasons.append("human_relation")
        if file_id not in held and undisposed_keeps.get(file_id, set()) - held_ops:
            # Another quarantine still keeps against this file; moving it
            # out would strand that quarantine's purge.
            reasons.append("keep_of_unresolved_quarantine")
        reasons_of[file_id] = reasons
    handovers = _plan_handovers(state_db, manifest, rows, held, reasons_of, adopted)
    quarantine, kept = [], []
    for file_id, row in sorted(rows.items()):
        reasons = reasons_of[file_id]
        entry = {"file_id": file_id, "raw_sha256": row["fp_raw_sha256"], "size": row["size"],
                 "held_operation_id": held.get(file_id), "waived_chars": coverage[file_id]["waived_chars"]}
        if handovers.get(file_id):
            entry["handover"] = handovers[file_id]
        (kept.append({**entry, "reasons": reasons}) if reasons else quarantine.append(entry))
    plan = {
        "kind": "merge_plan", "tool_version": TOOL_VERSION,
        "build_report_sha256": _sha(Path(build_path).read_bytes()),
        "review_sha256": _sha(Path(review_path).read_bytes()),
        "manifest_sha256": report["manifest_sha256"], "candidate_sha256": report["candidate_sha256"],
        "candidate_path": str(candidate_path), "destination": str(destination),
        "staging": str(Path(temp_dir).resolve() / STAGING_DIR / f"{report['candidate_sha256'][:16]}.txt"),
        "assessment_ids": sorted(assessment_ids),
        "supersedes": supersedes,
        "adopted_file_id": adopted["file_id"] if adopted else None,
        "coverage": coverage, "done": done, "quarantine": quarantine, "kept": kept,
        "blocked_reasons": sorted(set(problems)),
        # Broken bytes of an original the merged copy carries (U+FFFD).
        "replacement_chars": report.get("candidate_replacement_chars", 0),
    }
    plan["action_count"] = (0 if adopted else 1) + len(quarantine)
    plan["approval_identity"] = approval_identity(plan)
    # The join review and build report are approved evidence too (Pro C12).
    plan["plan_sha256"] = _canonical({k: plan[k] for k in (
        "manifest_sha256", "candidate_sha256", "destination", "assessment_ids", "adopted_file_id",
        "done", "quarantine", "kept", "blocked_reasons", "build_report_sha256", "review_sha256",
        "supersedes")})
    plan["apply_available"] = not plan["blocked_reasons"] and plan["action_count"] > 0
    return plan


def _guard_reasons(row):
    reasons = ["protected"] if row["protected"] else []
    if row["representative"] or row["variant_id"] is not None or row["assignment_state"] == "managed":
        reasons.append("managed_member")
    return reasons


def _plan_handovers(state_db, manifest, rows, held, reasons_of, adopted):
    """Representative handovers to the merged copy, base first.

    A managed original leaves only by handing its role to the merged copy
    (``representative_handover``): the first one's variant takes the merged
    copy in, and the others must then be sole members of other variants of
    the same work. A refused one is kept with ``protected``/``managed_member``
    and the refusal.
    """
    base = manifest["base"]["file_id"]
    handovers = {}
    conn = quarantine_review.open_readonly(state_db)
    try:
        if adopted is None:
            keep = {"file_id": None, "source": "house", "variant_id": None,
                    "assignment_state": "unassigned", "protected": 0, "represents": None}
        else:
            keep = _file_row(conn, adopted["file_id"])
        for file_id in sorted(rows, key=lambda fid: (fid != base, fid)):
            row = rows[file_id]
            if file_id in held or not representative_handover.needs_handover(conn, row):
                continue
            if reasons_of[file_id]:
                # Kept anyway: say what else would hold it.
                reasons_of[file_id] += _guard_reasons(row)
                continue
            try:
                handover = representative_handover.role(conn, row, keep)
            except representative_handover.HandoverRefused as exc:
                reasons_of[file_id] += _guard_reasons(row)
                reasons_of[file_id].append(f"no_handover:{exc}")
                continue
            handovers[file_id] = handover
            keep = representative_handover.kept_after(keep, handover)
    finally:
        conn.close()
    return handovers


# Blocks that a newly recorded merge_needed opinion on the same bytes lifts.
VERDICT_PROBLEMS = ("latest_verdict_not_merge_needed:", "merge_verdict_on_other_bytes:",
                    "merge_verdict_from_old_policy:")


def approval_identity(plan):
    """What a merge plan adopts, without the opinions that authorize it and
    without its progress.

    A stage-2 review batch approves this before it records the merge_needed
    opinions; the adoption re-plans and must match it, and so must a resumed
    adoption (``merge-plan`` shows it): the originals it disposes are the
    ones still to quarantine plus the ones already done (Pro B5, C12).
    """
    return _canonical({
        "manifest_sha256": plan["manifest_sha256"], "candidate_sha256": plan["candidate_sha256"],
        "destination": plan["destination"], "build_report_sha256": plan["build_report_sha256"],
        "review_sha256": plan["review_sha256"],
        "disposed": sorted({item["file_id"] for item in plan["quarantine"]}
                           | {item["file_id"] for item in plan["done"]}),
        "kept": sorted(item["file_id"] for item in plan["kept"]),
    })


def apply(state_db, plan_path, build_path, review_path, *, house_dir, temp_dir, index_path,
          confirm_count, confirm_plan_sha256):
    """Adopt a confirmed merge: ingest the candidate, quarantine covered originals.

    A held (already quarantined) original is moved to ``cleared`` against the
    merged copy instead. The status is ``needs_review`` when a post-check
    fails (house copy rebuilt from the manifest, Doctor, index); a failure
    mid-way leaves a state the next ``merge-plan`` resumes.
    """
    submitted = _load(plan_path)
    if submitted.get("kind") != "merge_plan":
        raise QuarantineReviewError("plan kind must be 'merge_plan'")
    if confirm_count != submitted["action_count"] or confirm_plan_sha256 != submitted["plan_sha256"]:
        raise QuarantineReviewError("confirmation count or plan SHA does not match the plan")
    return adopt(state_db, build_path, review_path, house_dir=house_dir, temp_dir=temp_dir,
                 index_path=index_path, plan_sha256=confirm_plan_sha256,
                 supersedes=submitted.get("supersedes") or ())


def _settled_doctor_issues(conn):
    """Doctor, after waiting out a transient extra link on files we own.

    A sync service can hold a second link to a file a managed move has just
    published (the merged copy, a quarantined original) for a moment, so a
    second merge in one batch, or the post-check, would see
    ``unsafe_file_link``. The scanner waits for the same thing. Only when
    every issue is such a link on a regular file we own does this wait for
    single links, and then a complete Doctor must be clean again.
    """
    import scanner

    issues = decision_store.doctor_issues(conn)
    paths = []
    for issue in issues:
        path = issue.get("path")
        if issue.get("kind") != "unsafe_file_link" or not path:
            return issues
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            return issues
        if not stat.S_ISREG(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
            return issues
        paths.append(path)
    if paths and scanner._wait_for_single_links(paths):
        issues = decision_store.doctor_issues(conn)
    return issues


def adopt(state_db, build_path, review_path, *, house_dir, temp_dir, index_path, plan_sha256, supersedes=()):
    """Adopt the merge whose current plan has ``plan_sha256`` (see ``apply``)."""
    import dedup_mutations
    from library_management import _backup_path, _prepare_current_fingerprint
    from library_review import _refresh_review_index

    report = _load(build_path)
    encodings = {fid: info["encoding"] for fid, info in report["sources"].items()}
    with mutation_lock_for_roots(house_dir, temp_dir, "merge-adoption"):
        plan = build_plan(state_db, build_path, review_path, temp_dir=temp_dir, house_dir=house_dir,
                          supersedes=supersedes)
        if plan["plan_sha256"] != plan_sha256 or not plan["apply_available"]:
            raise QuarantineReviewError("merge plan changed or is blocked; build a new plan")
        # Before any original moves: purge proves them again from this record.
        record_proof(state_db, report, _load(review_path))
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = _settled_doctor_issues(conn)
            if issues:
                raise QuarantineReviewError(f"doctor failed before merge adoption: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(Path(state_db), "merge_adoption"))
        finally:
            conn.close()
        staging = Path(plan["staging"])
        staged = False
        # A handover to the merged copy goes before the sole members that
        # need the merged copy to represent its variant already.
        order = {"handover": 0, "transfer": 1, "sole_member": 2}
        house_moves = sorted((e for e in plan["quarantine"] if not e["held_operation_id"]),
                             key=lambda e: order.get((e.get("handover") or {}).get("kind"), 3))
        held_moves = [e for e in plan["quarantine"] if e["held_operation_id"]]
        try:
            manifest_paths = []
            if plan["adopted_file_id"] is None:
                ensure_directory_nofollow(staging.parent, mode=0o700)
                copied = copy_no_clobber(plan["candidate_path"], staging,
                                         expected=inspect_regular_file(plan["candidate_path"]))
                staged = True
                if copied.destination_evidence.sha256 != plan["candidate_sha256"]:
                    raise QuarantineReviewError("staged candidate differs from the plan")
                manifest_paths.append(str(staging))
            else:
                manifest_paths.append(plan["destination"])
            conn = decision_store.connect_state_db(state_db)
            try:
                if plan["adopted_file_id"] is not None:
                    # Resumed: the merged copy is an ordinary house keep now.
                    _prepare_current_fingerprint(conn, plan["adopted_file_id"])
                decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir)
                manifest_paths += [conn.execute("SELECT canonical_path FROM files WHERE file_id = ?",
                                                (e["file_id"],)).fetchone()[0]
                                   for e in house_moves + [k for k in plan["kept"] if not k.get("held_operation_id")]]
            finally:
                conn.close()
            run_id, manifest_path = decision_store.prepare_actual_run(
                state_db, house_dir, temp_dir, manifest_paths=manifest_paths)
        except BaseException:
            # Nothing was ingested: remove the staged copy this call made.
            if staged and staging.is_file() and not staging.is_symlink() \
                    and inspect_regular_file(staging).sha256 == plan["candidate_sha256"]:
                staging.unlink()
            raise
        conn = decision_store.connect_state_db(state_db)
        quarantined = []
        reason = MERGE_REASON_PREFIX + plan["candidate_sha256"][:16]
        try:
            try:
                if plan["adopted_file_id"] is None:
                    with decision_store.transaction(conn):
                        row = decision_store.reconcile_file_metadata(conn, staging, source="temp")
                    ingested = dedup_mutations.ingest_to_house(conn, source_file_id=row["file_id"],
                                                               destination=plan["destination"], run_id=run_id)
                    new_file_id, keep_origin = row["file_id"], ingested["operation_id"]
                else:
                    # The intake belongs to the interrupted run, not this one.
                    new_file_id, keep_origin = plan["adopted_file_id"], None
                if held_moves:
                    with decision_store.transaction(conn):
                        for entry in held_moves:
                            # Already quarantined and held for this merge: its
                            # content is in the merged copy, which it now defers to.
                            quarantine_pipeline.transition_item(
                                conn, entry["held_operation_id"], "cleared", reason=reason,
                                actor="user_approval", current_keep_file_id=new_file_id)
                            quarantined.append({"file_id": entry["file_id"],
                                                "operation_id": entry["held_operation_id"], "held": True})
                quarantine_dir = Path(temp_dir).resolve() / "trash_bin" / QUARANTINE_SUBDIR
                ensure_directory_nofollow(quarantine_dir)
                for entry in house_moves:
                    handover = entry.get("handover")
                    if handover and handover["kind"] == "handover":
                        representative_handover.attach(conn, handover["variant_id"], new_file_id)
                    result = dedup_mutations.user_quarantine(
                        conn, source_file_id=entry["file_id"], keep_file_id=new_file_id,
                        replacement_file_id=representative_handover.replacement(handover, new_file_id),
                        quarantine_dir=quarantine_dir, run_id=run_id,
                        reason="user_approved_source_span_merge",
                        keep_origin_operation_id=keep_origin,
                        quarantine_item_state={"state": "cleared", "actor": "user_approval", "batch_id": None,
                                               "reason": reason},
                    )
                    quarantined.append({"file_id": entry["file_id"], "operation_id": result.get("operation_id")})
                decision_store.finish_actual_run(conn, run_id, success=True)
            except BaseException as exc:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
                raise
        finally:
            conn.close()
    # Post-checks: a failure here never undoes the committed adoption; it is
    # reported as needs_review.
    problems, rebuilt_ok, doctor, index = [], False, [], None
    try:
        if inspect_regular_file(plan["destination"]).sha256 != plan["candidate_sha256"]:
            problems.append("house_copy_differs")
        conn = decision_store.connect_state_db_readonly(state_db)
        try:
            rebuilt, _texts = _compose_from_history(conn, report["manifest"], encodings)
            doctor = _settled_doctor_issues(conn)
        finally:
            conn.close()
        rebuilt_ok = _sha(rebuilt.encode("utf-8")) == plan["candidate_sha256"]
    except Exception as exc:
        problems.append(f"post_check_error:{type(exc).__name__}")
    if not rebuilt_ok:
        problems.append("not_rebuilt_from_manifest")
    if doctor:
        problems.append(f"doctor:{doctor[0]['kind']}")
    try:
        index = _refresh_review_index(state_db=state_db, house_dir=house_dir, index_path=index_path,
                                      temp_dir=temp_dir)
    except Exception as exc:
        index = {"index_updated": False, "warning": f"index refresh failed: {exc}"}
    if not index.get("index_updated", True) or index.get("house_index_synced") is False:
        problems.append("index_refresh_failed")
    return {
        "kind": "merge_adoption_result", "status": "needs_review" if problems else "succeeded",
        "problems": sorted(set(problems)), "run_id": run_id,
        "manifest_path": manifest_path, "backup_path": str(backup),
        "new_file_id": new_file_id, "destination": plan["destination"],
        "candidate_sha256": plan["candidate_sha256"], "rebuilt_from_manifest": rebuilt_ok,
        "quarantined": quarantined, "already_done": plan["done"], "kept": plan["kept"],
        "doctor_issue_count": len(doctor), "index": index,
    }
