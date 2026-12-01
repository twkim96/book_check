"""Source-span merge of mutually incomplete copies (TXT only).

A merge keeps one copy (the base) byte for byte and inserts, at line
boundaries of the base, passages copied verbatim from other copies (donors).
No text is written by hand: the merge manifest lists only base and donor
file IDs, raw SHAs, decoded character offsets and anchors, so the candidate
can be rebuilt from the manifest alone and checked byte for byte.

Flow (docs/design/stage3-sweep.md, 5):

1. the AI picks insertion points and donor spans and writes a manifest;
2. ``build`` makes the candidate deterministically and verifies it (base
   reconstructed exactly, every insertion source-exact and absent from the
   base, line-boundary anchors, each donor's ordered coverage by the result);
3. the AI reads the splice points and writes a join review;
4. ``plan`` (read-only) re-derives the candidate from the current files and
   lists the adoption: ingest the candidate into the base's folder and
   quarantine every original the result fully covers;
5. ``apply`` adopts it through the managed house intake and user quarantine
   under one actual run, then rebuilds the house file from the manifest.

Every base/donor pair needs a recorded ``merge_needed`` verdict on the same
bytes (``ai_assessments``), so a merge always follows a sweep or cleanup read.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

import decision_store
import quarantine_pipeline
import quarantine_review
from mutation_io import (
    copy_no_clobber,
    ensure_directory_nofollow,
    inspect_regular_file,
    mutation_lock_for_roots,
)
from quarantine_review import QuarantineReviewError

TOOL_VERSION = "merge-candidates-1"
MIN_INSERT_CHARS = 500          # normalized characters per insertion
PROBE_CHARS = 100
QUARANTINE_SUBDIR = "merged_originals"
STAGING_DIR = ".merge_staging"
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


def _source(conn, file_id, raw_sha256):
    """Current active house TXT with exactly these bytes, strictly decoded."""
    row = conn.execute(
        "SELECT f.*, fp.raw_sha256 AS fp_raw_sha256, fp.encoding AS fp_encoding, fp.status AS fp_status, "
        "EXISTS (SELECT 1 FROM representatives r WHERE r.file_id = f.file_id) AS representative "
        "FROM files f LEFT JOIN fingerprints fp ON fp.fingerprint_id = f.current_fingerprint_id "
        "WHERE f.file_id = ?", (file_id,)).fetchone()
    if row is None or not row["active"] or row["source"] != "house":
        raise QuarantineReviewError(f"{file_id}: not an active house file")
    if not row["canonical_path"].lower().endswith(".txt"):
        raise QuarantineReviewError(f"{file_id}: merges support TXT only")
    if row["fp_raw_sha256"] != raw_sha256:
        raise QuarantineReviewError(f"{file_id}: fingerprint differs from the manifest SHA")
    raw, encoding, _ = quarantine_review._read_text(row["canonical_path"], row["fp_encoding"], 256 * 1024 * 1024)
    if _sha(raw) != raw_sha256:
        raise QuarantineReviewError(f"{file_id}: file bytes differ from the manifest SHA")
    evidence = inspect_regular_file(row["canonical_path"])
    if (evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns) != (
            row["dev"], row["ino"], row["size"], row["mtime_ns"]):
        raise QuarantineReviewError(f"{file_id}: file identity differs from the DB")
    # Offsets are in the strictly decoded text with original line endings.
    return dict(row), raw.decode(encoding, errors="strict"), encoding


def _at_line_start(text, offset):
    return offset == 0 or offset == len(text) or text[offset - 1] == "\n"


def _probe_absence(inserted, base_normalized):
    """Share of 100-char probes of an insertion that the base does not contain."""
    folded = _normalized(inserted)
    if len(folded) <= PROBE_CHARS:
        return 0.0, 0
    step = max(1, (len(folded) - PROBE_CHARS) // 12)
    probes = [folded[i:i + PROBE_CHARS] for i in range(0, len(folded) - PROBE_CHARS, step)][:13]
    absent = sum(1 for probe in probes if probe not in base_normalized)
    return absent / len(probes), len(probes)


def _validate_manifest(manifest):
    if manifest.get("kind") != "merge_manifest":
        raise QuarantineReviewError("manifest kind must be 'merge_manifest'")
    base = manifest.get("base") or {}
    insertions = manifest.get("insertions")
    if not base.get("file_id") or not base.get("raw_sha256"):
        raise QuarantineReviewError("manifest base needs file_id and raw_sha256")
    if not isinstance(insertions, list) or not insertions:
        raise QuarantineReviewError("manifest needs at least one insertion")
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
    """Every base/donor pair's latest verdict must be merge_needed on these bytes.

    Only the most recent non-legacy opinion on the pair counts, under the
    current judgment policy major: an older merge_needed that a later read
    replaced (or a verdict from an older policy) never authorizes a merge.
    ``assessment_ids`` collects the verdicts used, for the plan to pin.
    """
    import policy_manifest

    major = policy_manifest.judgment_major(policy_manifest.SWEEP_JUDGMENT_VERSION)
    base = manifest["base"]
    problems = []
    for donor in sorted({(e["donor"]["file_id"], e["donor"]["raw_sha256"]) for e in manifest["insertions"]}):
        expected = {base["file_id"]: base["raw_sha256"], donor[0]: donor[1]}
        row = conn.execute(
            "SELECT * FROM ai_assessments WHERE legacy_route IS NULL AND verdict != 'legacy_route' "
            "AND ((left_file_id = ? AND right_file_id = ?) OR (left_file_id = ? AND right_file_id = ?)) "
            "ORDER BY assessment_id DESC LIMIT 1",
            (base["file_id"], donor[0], donor[0], base["file_id"]),
        ).fetchone()
        if row is None or row["verdict"] != "merge_needed":
            problems.append(f"latest_verdict_not_merge_needed:{donor[0]}")
        elif {row["left_file_id"]: row["left_raw_sha256"], row["right_file_id"]: row["right_raw_sha256"]} != expected:
            problems.append(f"merge_verdict_on_other_bytes:{donor[0]}")
        elif policy_manifest.judgment_major(row["policy_version"]) != major:
            problems.append(f"merge_verdict_from_old_policy:{donor[0]}")
        elif assessment_ids is not None:
            assessment_ids.append(row["assessment_id"])
    return problems


def _compose(conn, manifest):
    """Candidate text and per-segment provenance; raises on any manifest error."""
    _validate_manifest(manifest)
    base_row, base_text, base_encoding = _source(conn, manifest["base"]["file_id"], manifest["base"]["raw_sha256"])
    donors = {}
    for entry in manifest["insertions"]:
        donor = entry["donor"]
        if donor["file_id"] not in donors:
            donors[donor["file_id"]] = _source(conn, donor["file_id"], donor["raw_sha256"])
        elif donors[donor["file_id"]][0]["fp_raw_sha256"] != donor["raw_sha256"]:
            raise QuarantineReviewError(f"{donor['file_id']}: donor SHA differs between insertions")
    base_normalized = _normalized(base_text)
    # What the candidate already holds: the base plus earlier insertions, so
    # the same passage taken from two donors is refused as a repeat.
    seen_normalized = [base_normalized]
    if any(e["insert_at"] == len(base_text) for e in manifest["insertions"]) and base_text \
            and not base_text.endswith("\n"):
        raise QuarantineReviewError("cannot append after a base that does not end with a newline")
    parts, segments, checks = [], [], []
    cursor = out = 0
    used_spans = {}
    for index, entry in enumerate(manifest["insertions"]):
        at = entry["insert_at"]
        if at > len(base_text) or not _at_line_start(base_text, at):
            raise QuarantineReviewError(f"insertion {index}: point is not a base line boundary")
        anchor = entry.get("anchor_before")
        if anchor is not None and base_text[max(0, at - len(anchor)):at] != anchor:
            raise QuarantineReviewError(f"insertion {index}: base anchor does not match")
        piece = base_text[cursor:at]
        parts.append(piece)
        segments.append({"kind": "base", "file_id": base_row["file_id"], "source_range": [cursor, at],
                         "output_range": [out, out + len(piece)], "text_sha256": _sha(piece.encode("utf-8"))})
        out += len(piece)
        _row, donor_text, _encoding = donors[entry["donor"]["file_id"]]
        inserted = []
        for start, end in entry["spans"]:
            if end > len(donor_text):
                raise QuarantineReviewError(f"insertion {index}: donor span beyond the text")
            if not (_at_line_start(donor_text, start) and _at_line_start(donor_text, end)):
                raise QuarantineReviewError(f"insertion {index}: donor span is not whole lines")
            if start == 0 and donor_text.startswith("\ufeff"):
                raise QuarantineReviewError(f"insertion {index}: donor span includes the byte order mark")
            for other in used_spans.get(entry["donor"]["file_id"], ()):
                if start < other[1] and other[0] < end:
                    raise QuarantineReviewError(f"insertion {index}: donor span used twice")
            used_spans.setdefault(entry["donor"]["file_id"], []).append((start, end))
            span = donor_text[start:end]
            parts.append(span)
            inserted.append(span)
            segments.append({"kind": "insert", "insertion": index, "file_id": entry["donor"]["file_id"],
                             "source_range": [start, end], "output_range": [out, out + len(span)],
                             "text_sha256": _sha(span.encode("utf-8"))})
            out += len(span)
        added = "".join(inserted)
        if at < len(base_text) and not added.endswith("\n"):
            # A donor span ending at a file end without a newline would glue
            # its last line to the next base line.
            raise QuarantineReviewError(f"insertion {index}: ends without a newline before more base text")
        absent, probes = _probe_absence(added, "\n".join(seen_normalized))
        if len(_normalized(added)) < MIN_INSERT_CHARS:
            raise QuarantineReviewError(f"insertion {index}: shorter than {MIN_INSERT_CHARS} normalized chars")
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
    segments.append({"kind": "base", "file_id": base_row["file_id"], "source_range": [cursor, len(base_text)],
                     "output_range": [out, out + len(tail)], "text_sha256": _sha(tail.encode("utf-8"))})
    candidate = "".join(parts)
    rebuilt_base = "".join(candidate[s["output_range"][0]:s["output_range"][1]]
                           for s in segments if s["kind"] == "base")
    if rebuilt_base != base_text:
        raise QuarantineReviewError("base is not reconstructed exactly")
    sources = {base_row["file_id"]: (base_row, base_text, base_encoding), **donors}
    return candidate, segments, checks, sources


def _coverage(source_path, encoding, candidate_path):
    """Is every non-empty line of the original in the candidate, in order?

    A disposal needs the whole original preserved, so this is exact
    containment (each normalized line matched to a later candidate line),
    not a similarity score: one unexplained line keeps the original.
    """
    from text_preview import read_normalized_line_sequence

    source = read_normalized_line_sequence(source_path, encoding or "utf-8")
    target = read_normalized_line_sequence(candidate_path, "utf-8")
    cursor, missing_lines, missing_chars, first_missing = 0, 0, 0, None
    lines = target.lines
    for index, line in enumerate(source.lines):
        probe = cursor
        while probe < len(lines) and lines[probe] != line:
            probe += 1
        if probe == len(lines):     # not in the rest of the candidate: missing
            missing_lines += 1
            missing_chars += len(line)
            first_missing = index if first_missing is None else first_missing
            continue
        cursor = probe + 1
    return {"source_lines": len(source.lines), "source_chars": source.total_chars,
            "missing_lines": missing_lines, "missing_chars": missing_chars,
            "first_missing_line_index": first_missing, "covered": missing_lines == 0}


def _write_new(path, data: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def build(state_db, manifest_path, output_dir):
    """Make and verify a candidate; writes two new files into a private directory."""
    manifest = _load(manifest_path)
    output_dir = Path(output_dir)
    if not output_dir.is_dir() or (output_dir.stat().st_mode & 0o077):
        raise QuarantineReviewError("output directory must exist and be private (0700)")
    conn = quarantine_review.open_readonly(state_db)
    try:
        candidate, segments, checks, sources = _compose(conn, manifest)
        verdict_problems = _assessment_problems(conn, manifest)
    finally:
        conn.close()
    data = candidate.encode("utf-8")
    candidate_sha = _sha(data)
    candidate_path = output_dir / f"merge-{candidate_sha[:16]}.txt"
    _write_new(candidate_path, data)
    coverage = {file_id: _coverage(row["canonical_path"], encoding, candidate_path)
                for file_id, (row, _text, encoding) in sources.items()}
    base_path = Path(sources[manifest["base"]["file_id"]][0]["canonical_path"])
    report = {
        "kind": "merge_build", "tool_version": TOOL_VERSION,
        "manifest": manifest, "manifest_sha256": _canonical(manifest),
        "destination": str(base_path.with_name(base_path.stem + " [복구합본].txt")),
        # Provenance of the decoded text each offset refers to.
        "sources": {file_id: {"raw_sha256": row["fp_raw_sha256"], "encoding": encoding,
                              "bom": text.startswith("\ufeff")}
                    for file_id, (row, text, encoding) in sources.items()},
        "candidate_path": str(candidate_path), "candidate_sha256": candidate_sha,
        "candidate_chars": len(candidate), "segments": segments, "insertions": checks,
        "base_reconstructed_exactly": True, "insertions_source_exact": True,
        "coverage": coverage, "verdict_problems": verdict_problems,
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


def build_plan(state_db, build_path, review_path, *, temp_dir):
    """Read-only adoption list for one verified candidate.

    An adoption interrupted after its intake (or after some originals were
    quarantined) is resumed: the merged house copy and the originals already
    quarantined into it are recognised, and only the rest is planned.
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
    destination = Path(report["destination"])
    source_ids = [manifest["base"]["file_id"], *dict.fromkeys(e["donor"]["file_id"] for e in manifest["insertions"])]
    expected_sha = {manifest["base"]["file_id"]: manifest["base"]["raw_sha256"],
                    **{e["donor"]["file_id"]: e["donor"]["raw_sha256"] for e in manifest["insertions"]}}
    conn = quarantine_review.open_readonly(state_db)
    try:
        assessment_ids = []
        problems = _assessment_problems(conn, manifest, assessment_ids)
        cutoff = quarantine_pipeline.pipeline_cutoff(conn)
        adopted, ingest_operation_id = _adopted_file(conn, destination, report["candidate_sha256"])
        rows, done = {}, []
        if adopted is None:
            candidate, _segments, _checks, sources = _compose(conn, manifest)
            rows = {file_id: row for file_id, (row, _t, _e) in sources.items()}
            if destination.exists() or destination.is_symlink() or conn.execute(
                    "SELECT 1 FROM files WHERE canonical_path = ?", (str(destination),)).fetchone():
                problems.append("destination_occupied")
        else:
            # Resume: rebuild from wherever each original now is.
            candidate = _compose_from_history(conn, manifest)[0]
            for file_id in source_ids:
                merged = conn.execute(
                    "SELECT operation_id FROM operations WHERE action = 'user_quarantine' AND state = 'committed' "
                    "AND file_id = ? AND keep_file_id = ? ORDER BY operation_id DESC LIMIT 1",
                    (file_id, adopted["file_id"])).fetchone()
                if merged is not None:
                    done.append({"file_id": file_id, "operation_id": merged[0]})
                    continue
                try:
                    rows[file_id] = _source(conn, file_id, expected_sha[file_id])[0]
                except QuarantineReviewError:
                    problems.append(f"source_moved:{file_id}")
        human = set()
        for file_id in rows:
            for decision in conn.execute(
                "SELECT decision_id, evidence_json FROM decisions WHERE active = 1 "
                "AND (left_file_id = ? OR right_file_id = ?)", (file_id, file_id)):
                if quarantine_pipeline.is_human_decision(decision, cutoff):
                    human.add(file_id)
    finally:
        conn.close()
    if _sha(candidate.encode("utf-8")) != report["candidate_sha256"]:
        problems.append("candidate_not_reproducible")
    quarantine, kept = [], []
    for file_id, row in sorted(rows.items()):
        reasons = []
        if not report["coverage"].get(file_id, {}).get("covered"):
            reasons.append("not_fully_covered")
        if row["protected"]:
            reasons.append("protected")
        if row["representative"] or row["variant_id"] is not None or row["assignment_state"] == "managed":
            reasons.append("managed_member")
        if file_id in human:
            reasons.append("human_relation")
        entry = {"file_id": file_id, "raw_sha256": row["fp_raw_sha256"], "size": row["size"]}
        (kept.append({**entry, "reasons": reasons}) if reasons else quarantine.append(entry))
    plan = {
        "kind": "merge_plan", "tool_version": TOOL_VERSION,
        "build_report_sha256": _sha(Path(build_path).read_bytes()),
        "review_sha256": _sha(Path(review_path).read_bytes()),
        "manifest_sha256": report["manifest_sha256"], "candidate_sha256": report["candidate_sha256"],
        "candidate_path": str(candidate_path), "destination": str(destination),
        "staging": str(Path(temp_dir).resolve() / STAGING_DIR / f"{report['candidate_sha256'][:16]}.txt"),
        "assessment_ids": sorted(assessment_ids),
        "adopted_file_id": adopted["file_id"] if adopted else None,
        "ingest_operation_id": ingest_operation_id,
        "done": done, "quarantine": quarantine, "kept": kept, "blocked_reasons": sorted(set(problems)),
    }
    plan["action_count"] = (0 if adopted else 1) + len(quarantine)
    plan["plan_sha256"] = _canonical({k: plan[k] for k in (
        "manifest_sha256", "candidate_sha256", "destination", "assessment_ids", "adopted_file_id",
        "done", "quarantine", "kept", "blocked_reasons")})
    plan["apply_available"] = not plan["blocked_reasons"] and plan["action_count"] > 0
    return plan


def apply(state_db, plan_path, build_path, review_path, *, house_dir, temp_dir, index_path,
          confirm_count, confirm_plan_sha256):
    """Adopt a confirmed merge: ingest the candidate, quarantine covered originals.

    The status is ``needs_review`` when a post-check fails (house copy rebuilt
    from the manifest, Doctor, index); a failure mid-way leaves a state the
    next ``merge-plan`` resumes.
    """
    import dedup_mutations
    from library_management import _backup_path, _prepare_current_fingerprint
    from library_review import _refresh_review_index

    submitted = _load(plan_path)
    if submitted.get("kind") != "merge_plan":
        raise QuarantineReviewError("plan kind must be 'merge_plan'")
    if confirm_count != submitted["action_count"] or confirm_plan_sha256 != submitted["plan_sha256"]:
        raise QuarantineReviewError("confirmation count or plan SHA does not match the plan")
    with mutation_lock_for_roots(house_dir, temp_dir, "merge-adoption"):
        plan = build_plan(state_db, build_path, review_path, temp_dir=temp_dir)
        if plan["plan_sha256"] != submitted["plan_sha256"] or not plan["apply_available"]:
            raise QuarantineReviewError("merge plan changed or is blocked; build a new plan")
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise QuarantineReviewError(f"doctor failed before merge adoption: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(Path(state_db), "merge_adoption"))
        finally:
            conn.close()
        manifest_paths = []
        staging = Path(plan["staging"])
        if plan["adopted_file_id"] is None:
            ensure_directory_nofollow(staging.parent, mode=0o700)
            copied = copy_no_clobber(plan["candidate_path"], staging,
                                     expected=inspect_regular_file(plan["candidate_path"]))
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
                                            (e["file_id"],)).fetchone()[0] for e in plan["quarantine"] + plan["kept"]]
        finally:
            conn.close()
        run_id, manifest_path = decision_store.prepare_actual_run(
            state_db, house_dir, temp_dir, manifest_paths=manifest_paths)
        conn = decision_store.connect_state_db(state_db)
        quarantined = []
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
                quarantine_dir = Path(temp_dir).resolve() / "trash_bin" / QUARANTINE_SUBDIR
                ensure_directory_nofollow(quarantine_dir)
                for entry in plan["quarantine"]:
                    result = dedup_mutations.user_quarantine(
                        conn, source_file_id=entry["file_id"], keep_file_id=new_file_id,
                        quarantine_dir=quarantine_dir, run_id=run_id,
                        reason="user_approved_source_span_merge",
                        keep_origin_operation_id=keep_origin,
                        quarantine_item_state={
                            "state": "cleared", "actor": "user_approval", "batch_id": None,
                            "reason": f"user_approval:merge:{plan['candidate_sha256'][:16]}"},
                    )
                    quarantined.append({"file_id": entry["file_id"], "operation_id": result.get("operation_id")})
                decision_store.finish_actual_run(conn, run_id, success=True)
            except BaseException as exc:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
                raise
        finally:
            conn.close()
    problems = []
    if inspect_regular_file(plan["destination"]).sha256 != plan["candidate_sha256"]:
        problems.append("house_copy_differs")
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        rebuilt = _compose_from_history(conn, _load(build_path)["manifest"])[0]
        doctor = decision_store.doctor_issues(conn)
    finally:
        conn.close()
    rebuilt_ok = _sha(rebuilt.encode("utf-8")) == plan["candidate_sha256"]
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
        "problems": problems, "run_id": run_id,
        "manifest_path": manifest_path, "backup_path": str(backup),
        "new_file_id": new_file_id, "destination": plan["destination"],
        "candidate_sha256": plan["candidate_sha256"], "rebuilt_from_manifest": rebuilt_ok,
        "quarantined": quarantined, "already_done": plan["done"], "kept": plan["kept"],
        "doctor_issue_count": len(doctor), "index": index,
    }


def _compose_from_history(conn, manifest):
    """Rebuild after adoption: originals may now sit in quarantine, so read
    each source at its recorded path (house or quarantine) by raw SHA."""
    paths = {}
    for file_id in {manifest["base"]["file_id"], *(e["donor"]["file_id"] for e in manifest["insertions"])}:
        row = conn.execute("SELECT canonical_path FROM files WHERE file_id = ?", (file_id,)).fetchone()
        quarantined = conn.execute(
            "SELECT quarantine_path FROM operations WHERE file_id = ? AND action = 'user_quarantine' "
            "AND state = 'committed' ORDER BY operation_id DESC LIMIT 1", (file_id,)).fetchone()
        paths[file_id] = quarantined[0] if quarantined and quarantined[0] else row[0]
    texts = {}
    for file_id, path in paths.items():
        raw = Path(path).read_bytes()
        expected = manifest["base"]["raw_sha256"] if file_id == manifest["base"]["file_id"] else next(
            e["donor"]["raw_sha256"] for e in manifest["insertions"] if e["donor"]["file_id"] == file_id)
        if _sha(raw) != expected:
            raise QuarantineReviewError(f"{file_id}: source bytes changed after adoption")
        encoding = conn.execute(
            "SELECT encoding FROM fingerprints WHERE file_id = ? AND raw_sha256 = ? AND encoding IS NOT NULL "
            "ORDER BY fingerprint_id DESC LIMIT 1", (file_id, expected)).fetchone()
        texts[file_id] = raw.decode(encoding[0] if encoding else "utf-8", errors="strict")
    out = []
    cursor = 0
    base_text = texts[manifest["base"]["file_id"]]
    for entry in manifest["insertions"]:
        out.append(base_text[cursor:entry["insert_at"]])
        donor_text = texts[entry["donor"]["file_id"]]
        out.extend(donor_text[a:b] for a, b in entry["spans"])
        cursor = entry["insert_at"]
    out.append(base_text[cursor:])
    return "".join(out), None, None, None

