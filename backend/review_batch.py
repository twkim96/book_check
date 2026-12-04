"""Stage 2: carry out an approved AI batch on open review relations.

The AI reads open (held) review relations and writes a batch of steps.  This
command turns the batch into a plan bound to the current raw SHA of both
files of every relation, and after the user confirms the plan's count and SHA
it performs exactly what a person would do by hand:

* ``decide``: record a final relation verdict (``dedup_decisions.py decide``);
  a held (queue) file of the relation is returned to where it was held from
  in the same approval, so the next run takes it in;
* ``discard``: permanently delete the file, keeping the relation's other
  file, which must be an active house file: the approval covers both the
  managed quarantine and the managed purge, run in the same apply (the purge
  re-checks that the deleted bytes and the kept house copy are the approved
  SHAs);
* ``accept``: move a temp/queue file into ``txt_temp/review_actions/house/``;
* ``extract``: copy whole lines of one relation file (text of another work
  that is in no other library file) into a new UTF-8 file in
  ``txt_temp/review_actions/house/``, which the next Folderling run takes in
  as a new house file; the source file is not changed (dispose of it in a
  later batch, once the extract is in the house);
* ``merge``: adopt a verified source-span merge of the relation's two TXT
  files (``quarantine_review.py merge-build`` and a join review): the AI's
  ``merge_needed`` opinion is recorded and the merge adopted through the
  managed merge path (intake of the merged copy, quarantine of the covered
  originals) in the same approval;
* ``human``: record the AI's opinion that only a person can judge the
  relation (``ai_review_assessment`` with the ``human`` route, bound to both
  files' bytes and an evidence file), so the dashboard and the review queue
  show it as a human check instead of AI work; nothing else changes.

Accepted files are claimed and ingested by the next Folderling run through
the managed review-action path (backup, manifest, journal, Doctor).  Every
other change runs here through the managed paths under the roots lock.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import decision_store
import representative_handover
import review_actions
import review_routing
from mutation_io import (
    ensure_directory_nofollow,
    inspect_regular_file,
    mutation_lock_for_roots,
    rename_exclusive,
    write_private_new,
)
from project_paths import FILE_INDEX, HOUSE_DIR, STATE_DB, TEMP_DIR
from state_schema import FINAL_VERDICTS


BATCH_KIND = "open_review_batch"
PLAN_KIND = "open_review_plan"
TOOL_VERSION = "review-batch-2"
STEP_ACTIONS = ("decide", "discard", "accept", "merge", "extract", "human")
EXTRACT_MIN_CHARS = 500
DISCARD_QUARANTINE_SUBDIR = "user_discard_quarantine"
DISCARD_REASON_PREFIX = "user_approval:review_batch:"
VARIANT_KINDS = ("base", "revision", "adult", "translation", "other")


class ReviewBatchError(RuntimeError):
    pass


def _current_raw_sha(conn, file_row):
    row = conn.execute(
        "SELECT raw_sha256 FROM fingerprints WHERE fingerprint_id = ?",
        (file_row["current_fingerprint_id"],),
    ).fetchone()
    return row["raw_sha256"] if row else None


QUEUE_ORIGIN_ACTIONS = ("suspected_move", "warning_move", "house_review_move")


def _restore_target(conn, label, row):
    origin = conn.execute(
        f"""
        SELECT source_path FROM operations
        WHERE file_id = ? AND state = 'committed'
          AND action IN ({",".join("?" for _ in QUEUE_ORIGIN_ACTIONS)})
        ORDER BY operation_id DESC LIMIT 1
        """,
        (row["file_id"], *QUEUE_ORIGIN_ACTIONS),
    ).fetchone()
    if origin is None:
        raise ReviewBatchError(f"{label}: held file {row['file_id']} has no committed queue origin")
    path, destination = Path(row["canonical_path"]), Path(origin["source_path"])
    if not path.is_file() or path.is_symlink():
        raise ReviewBatchError(f"{label}: held file {path} is missing")
    if destination.exists() or destination.is_symlink():
        raise ReviewBatchError(f"{label}: restore destination {destination} is already taken")
    return {"file_id": row["file_id"], "path": str(path), "destination": str(destination)}


def _state_db_path(conn):
    return next(row["file"] for row in conn.execute("PRAGMA database_list") if row["name"] == "main")


def _merge_step(conn, label, entry, pair, expected, temp_dir, house_dir):
    """The adoption a merge step approves (see ``merge_candidates``)."""
    import merge_candidates
    from quarantine_review import QuarantineReviewError

    build_path, review_path = entry.get("build"), entry.get("join_review")
    if not build_path or not review_path:
        raise ReviewBatchError(f"{label}: a merge names its build report and join review")
    try:
        manifest = merge_candidates._load(build_path).get("manifest") or {}
        members = {manifest["base"]["file_id"]: manifest["base"]["raw_sha256"]}
        for insertion in manifest["insertions"]:
            members[insertion["donor"]["file_id"]] = insertion["donor"]["raw_sha256"]
        originals = dict(members)
        # A removal's holder is the relation's other file: it keeps the text
        # the merge cuts from the base, and stays as it is.
        holders = merge_candidates._holders(manifest)
        members.update(holders)
    except (QuarantineReviewError, KeyError, TypeError) as exc:
        raise ReviewBatchError(f"{label}: unreadable merge build report: {exc}") from exc
    if members != {file_id: expected[file_id] for file_id in pair}:
        raise ReviewBatchError(
            f"{label}: the merge must be built from exactly this relation's two files, as the AI read them"
        )
    try:
        plan = merge_candidates.build_plan(_state_db_path(conn), build_path, review_path,
                                           temp_dir=temp_dir, house_dir=house_dir,
                                           supersedes=entry.get("supersedes") or ())
    except (QuarantineReviewError, OSError) as exc:
        raise ReviewBatchError(f"{label}: {exc}") from exc
    # The AI's merge_needed opinion is recorded by this approval (apply).
    blocked = [reason for reason in plan["blocked_reasons"]
               if not reason.startswith(merge_candidates.VERDICT_PROBLEMS)]
    if blocked:
        raise ReviewBatchError(f"{label}: merge blocked: {', '.join(blocked)}")
    if plan["adopted_file_id"] is not None or plan["done"]:
        raise ReviewBatchError(
            f"{label}: an interrupted adoption resumes with quarantine_review.py merge-plan / merge-apply"
        )
    disposed = sorted(item["file_id"] for item in plan["quarantine"])
    if not set(disposed) & set(pair):
        raise ReviewBatchError(f"{label}: the merge disposes neither file of the relation")
    base = manifest["base"]["file_id"]
    return {
        "build": str(Path(build_path).resolve()), "join_review": str(Path(review_path).resolve()),
        "build_report_sha256": plan["build_report_sha256"], "review_sha256": plan["review_sha256"],
        "candidate_sha256": plan["candidate_sha256"], "merge_destination": plan["destination"],
        "merge_identity": merge_candidates.approval_identity(plan),
        "merge_quarantine": disposed,
        "merge_handovers": {item["file_id"]: item["handover"]["kind"]
                            for item in plan["quarantine"] if item.get("handover")},
        "merge_kept": [{"file_id": item["file_id"], "reasons": item["reasons"]} for item in plan["kept"]],
        "merge_pairs": sorted(sorted((base, file_id)) for file_id in originals if file_id != base),
        **({"merge_holders": sorted(holders)} if holders else {}),
        **({"merge_replacement_chars": plan["replacement_chars"]} if plan["replacement_chars"] else {}),
    }


def _extract_step(conn, label, entry, pair, expected, temp_dir):
    """A new file of whole lines of one relation file (see ``extract``)."""
    import merge_candidates
    from quarantine_review import QuarantineReviewError

    # A batch entry names file_id/start/end/name; a plan step (re-planned at
    # apply) carries them as extract_* (a step's file_id means a moved file).
    file_id = entry.get("file_id", entry.get("extract_file_id"))
    start, end = entry.get("start"), entry.get("end")
    if start is None and end is None and isinstance(entry.get("extract_range"), list):
        start, end = entry["extract_range"]
    name = entry.get("name") or (Path(entry["extract_destination"]).name if entry.get("extract_destination") else None)
    if file_id not in pair:
        raise ReviewBatchError(f"{label}: file_id must be one of the review files")
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise ReviewBatchError(f"{label}: an extract names [start, end) character offsets")
    if not isinstance(name, str) or Path(name).name != name or not name.lower().endswith(".txt") \
            or name.startswith(".") or not name[:-4].strip():
        raise ReviewBatchError(f"{label}: an extract names a plain .txt file name")
    try:
        row, text, encoding, _held = merge_candidates._source(conn, file_id, expected[file_id])
    except (QuarantineReviewError, OSError) as exc:
        raise ReviewBatchError(f"{label}: {exc}") from exc
    if end > len(text) or not (merge_candidates._at_line_start(text, start)
                               and merge_candidates._at_line_start(text, end)):
        raise ReviewBatchError(f"{label}: an extract is whole lines of the file")
    piece = text[start:end].lstrip(merge_candidates.BOM) if start == 0 else text[start:end]
    if len(merge_candidates._normalized(piece)) < EXTRACT_MIN_CHARS:
        raise ReviewBatchError(f"{label}: an extract is at least {EXTRACT_MIN_CHARS} normalized chars")
    data = piece.encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    destination = review_actions.action_directories(temp_dir)["house"] / name
    if destination.exists() or destination.is_symlink():
        raise ReviewBatchError(f"{label}: {destination} is already taken")
    if conn.execute(
        "SELECT 1 FROM files f JOIN fingerprints fp ON fp.fingerprint_id = f.current_fingerprint_id "
        "WHERE f.active = 1 AND fp.raw_sha256 = ?", (sha,)
    ).fetchone():
        # Intake would refuse it as a copy of a tracked file (Pro C7): the
        # library already holds this text, so nothing needs extracting.
        raise ReviewBatchError(f"{label}: the library already holds exactly this extract")
    lines = [line for line in piece.splitlines() if line.strip()]
    return {
        "extract_file_id": file_id, "extract_path": row["canonical_path"], "extract_range": [start, end], "extract_encoding": encoding,
        "extract_sha256": sha, "extract_bytes": len(data),
        "extract_chars": len(piece), "extract_replacement_chars": piece.count(merge_candidates.REPLACEMENT),
        "extract_head": [line.strip()[:80] for line in lines[:3]],
        "extract_tail": [line.strip()[:80] for line in lines[-2:]],
        "extract_destination": str(destination),
        "extract_staging": str(Path(temp_dir).resolve() / merge_candidates.STAGING_DIR / f"extract-{sha[:16]}.txt"),
    }


def _write_extract(step):
    """Write an approved extract, if the source still yields exactly it."""
    import merge_candidates

    text, _encoding = merge_candidates._read_exact(
        step["extract_path"], step["extract_encoding"], step["raw_sha256"][step["extract_file_id"]],
        step["extract_file_id"])
    start, end = step["extract_range"]
    piece = text[start:end].lstrip(merge_candidates.BOM) if start == 0 else text[start:end]
    data = piece.encode("utf-8")
    if hashlib.sha256(data).hexdigest() != step["extract_sha256"]:
        raise ReviewBatchError(f"review {step['review_id']}: the extract differs from the approved one")
    destination, staging = Path(step["extract_destination"]), Path(step["extract_staging"])
    ensure_directory_nofollow(destination.parent)
    ensure_directory_nofollow(staging.parent)
    # Written whole and synced away from the inbox, then published without
    # replacing anything: an interrupted write never leaves a partial file
    # where the next Folderling run would take it in (Pro C7).
    if staging.is_symlink() or staging.exists():
        staging.unlink()
    merge_candidates._write_new(staging, data)
    if inspect_regular_file(staging).sha256 != step["extract_sha256"]:
        staging.unlink()
        raise ReviewBatchError(f"review {step['review_id']}: the written extract differs")
    rename_exclusive(staging, destination)
    return {"review_id": step["review_id"], "destination": str(destination), "sha256": step["extract_sha256"]}


def _check_step(conn, temp_dir, entry, house_dir=None):
    review_id = entry.get("review_id")
    action = entry.get("action")
    label = f"review {review_id}"
    if action not in STEP_ACTIONS:
        raise ReviewBatchError(f"{label}: unknown action {action!r}")
    if not str(entry.get("reason") or "").strip():
        raise ReviewBatchError(f"{label}: reason is required")
    review = conn.execute(
        "SELECT * FROM review_items WHERE review_id = ?", (review_id,)
    ).fetchone()
    if review is None:
        raise ReviewBatchError(f"{label}: no such review")
    if review["state"] not in ("pending", "deferred"):
        raise ReviewBatchError(f"{label}: review is already {review['state']}")
    pair = (review["candidate_file_id"], review["reference_file_id"])
    expected = entry.get("raw_sha256") or {}
    if set(expected) != set(pair):
        raise ReviewBatchError(f"{label}: raw_sha256 must name exactly the two review files")
    files = {}
    for file_id in pair:
        row = conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
        if row is None or not row["active"]:
            raise ReviewBatchError(f"{label}: {file_id} is not an active file")
        if _current_raw_sha(conn, row) != expected[file_id]:
            raise ReviewBatchError(f"{label}: {file_id} changed since the AI read it")
        # The bytes themselves, not only the fingerprint: an edit that keeps
        # size, mtime and inode passes Doctor and the DB (Pro C6).
        try:
            actual = inspect_regular_file(Path(row["canonical_path"])).sha256
        except (OSError, ValueError) as exc:
            raise ReviewBatchError(f"{label}: {file_id} cannot be read: {exc}") from exc
        if actual != expected[file_id]:
            raise ReviewBatchError(f"{label}: {file_id} changed on disk since the AI read it")
        files[file_id] = row

    step = {
        "review_id": review_id,
        "action": action,
        "raw_sha256": {file_id: expected[file_id] for file_id in sorted(pair)},
        "reason": str(entry["reason"]).strip(),
    }
    if action in ("merge", "discard"):
        # An earlier decision to keep the two apart is overturned only by a
        # batch that names it (the plan shows it); a person's is never.
        human, other = representative_handover.decisions_between(conn, *pair)
        if human:
            raise ReviewBatchError(f"{label}: a person's decision {human} keeps these files apart")
        if sorted(entry.get("supersedes") or []) != other:
            raise ReviewBatchError(
                f"{label}: active decisions {other} keep these files apart; name them in supersedes "
                "to overturn them" if other else f"{label}: supersedes names no active decision")
        if other:
            step["supersedes"] = other
    if action == "merge":
        step.update(_merge_step(conn, label, entry, pair, expected, temp_dir, house_dir))
        return step
    if action == "extract":
        step.update(_extract_step(conn, label, entry, pair, expected, temp_dir))
        return step
    if action == "human":
        evidence_path, evidence_sha = entry.get("evidence_path"), entry.get("evidence_sha256")
        if not isinstance(evidence_path, str) or not isinstance(evidence_sha, str) \
                or not review_routing._SHA.fullmatch(evidence_sha):
            raise ReviewBatchError(f"{label}: a human route needs an evidence file and its SHA")
        evidence_path = str(Path(evidence_path).absolute())
        if not review_routing._valid_evidence(evidence_path, evidence_sha):
            raise ReviewBatchError(f"{label}: evidence file missing or SHA mismatch")
        try:
            # The route's own file checks, so the plan fails, not the apply.
            review_routing._snapshot(conn, review)
        except (ValueError, OSError) as exc:
            raise ReviewBatchError(f"{label}: {exc}") from exc
        step.update(classification=str(entry.get("classification") or "human_needed").strip(),
                    evidence_path=evidence_path, evidence_sha256=evidence_sha)
        return step
    if action == "decide":
        verdict = entry.get("verdict")
        variant_kind = entry.get("variant_kind") or "other"
        if verdict not in FINAL_VERDICTS:
            raise ReviewBatchError(f"{label}: unknown verdict {verdict!r}")
        if variant_kind not in VARIANT_KINDS:
            raise ReviewBatchError(f"{label}: unknown variant_kind {variant_kind!r}")
        try:
            decision_store.preview_decision(
                conn,
                review_id=review_id,
                candidate_file_id=pair[0],
                reference_file_id=pair[1],
                verdict=verdict,
            )
        except (KeyError, ValueError, RuntimeError) as exc:
            raise ReviewBatchError(f"{label}: {exc}") from exc
        step.update(
            candidate_file_id=pair[0],
            reference_file_id=pair[1],
            verdict=verdict,
            variant_kind=variant_kind,
        )
        held = [files[file_id] for file_id in pair if files[file_id]["source"] == "queue"]
        if held:
            # A decision makes a held (queue) file managed and representative,
            # which the auditor only reads in house and temp: the same approval
            # returns it to where it was held from, so the next Folderling run
            # takes it in (or holds it again for a relation not yet decided).
            if verdict == "same_content":
                raise ReviewBatchError(
                    f"{label}: a held file with the same content is discarded, not decided"
                )
            step["restore"] = [_restore_target(conn, label, row) for row in held]
        return step

    file_id = entry.get("file_id")
    if file_id not in files:
        raise ReviewBatchError(f"{label}: file_id must be one of the review files")
    row = files[file_id]
    handover = None
    if action == "discard":
        representative = conn.execute(
            "SELECT 1 FROM representatives WHERE file_id = ?", (file_id,)
        ).fetchone()
        if row["protected"] or representative:
            # A managed representative goes only by handing its role over
            # (shown in the plan, so the approval covers it).
            keep_row = files[next(other for other in pair if other != file_id)]
            try:
                handover = representative_handover.role(conn, row, keep_row)
            except representative_handover.HandoverRefused as exc:
                raise ReviewBatchError(f"{label}: {exc}") from exc
    elif row["source"] not in ("temp", "queue"):
        raise ReviewBatchError(f"{label}: only a temp or queue file can be accepted")
    path = Path(row["canonical_path"])
    try:
        evidence = inspect_regular_file(path)
    except OSError as exc:
        raise ReviewBatchError(f"{label}: cannot read {path}: {exc}") from exc
    if evidence.sha256 != expected[file_id]:
        raise ReviewBatchError(f"{label}: {path.name} bytes differ from the recorded SHA")
    identity = [evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns]
    if action == "discard":
        # The purge deletes the bytes for good: the copy that survives must
        # already be in the house (a held keep is accepted first, and its
        # pair discarded in a later batch once it is taken in).
        keep_id = next(other for other in pair if other != file_id)
        keep = files[keep_id]
        if keep["source"] != "house":
            raise ReviewBatchError(
                f"{label}: the kept file is not in the house yet; accept it first and "
                "discard this one in a later batch"
            )
        try:
            keep_evidence = inspect_regular_file(keep["canonical_path"])
        except OSError as exc:
            raise ReviewBatchError(f"{label}: cannot read the kept file: {exc}") from exc
        if keep_evidence.sha256 != expected[keep_id]:
            raise ReviewBatchError(f"{label}: the kept file's bytes differ from the recorded SHA")
        step.update(file_id=file_id, path=str(path), identity=identity, size=evidence.size,
                    keep_file_id=keep_id, keep_path=keep["canonical_path"])
        if handover is not None:
            step["handover"] = handover
        return step
    inbox = review_actions.action_directories(temp_dir)["house"]
    destination = inbox / path.name
    if destination.exists() or destination.is_symlink():
        raise ReviewBatchError(f"{label}: {destination} is already taken")
    step.update(file_id=file_id, path=str(path), destination=str(destination), identity=identity)
    return step


def _plan_sha(steps):
    payload = json.dumps(steps, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_plan(conn, temp_dir, batch, *, house_dir=None):
    """Validate an AI batch against the current DB and files (read-only)."""
    if not isinstance(batch, dict) or batch.get("kind") not in (BATCH_KIND, PLAN_KIND):
        raise ReviewBatchError(f"expected a {BATCH_KIND} document")
    entries = batch.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ReviewBatchError("the batch has no entries")
    steps = [_check_step(conn, temp_dir, entry, house_dir) for entry in entries]
    moved = [step["file_id"] for step in steps if "file_id" in step]
    if len(moved) != len(set(moved)):
        raise ReviewBatchError("a file is moved by more than one step")
    targets = [step["destination"] for step in steps if "destination" in step]
    if len(targets) != len(set(targets)):
        raise ReviewBatchError("two steps move files to the same inbox name")
    decided = [step["review_id"] for step in steps if step["action"] == "decide"]
    if len(decided) != len(set(decided)):
        raise ReviewBatchError("a review is decided more than once")
    routed = [step["review_id"] for step in steps if step["action"] == "human"]
    if len(routed) != len(set(routed)) or set(routed) & {
            step["review_id"] for step in steps if step["action"] != "human"}:
        raise ReviewBatchError("a review sent to a person has another step in this batch")
    # A decision can make a file managed, protected or a representative, which
    # the inbox then refuses to move: never decide on a file this batch moves.
    decided_files = {
        file_id for step in steps if step["action"] == "decide"
        for file_id in (step["candidate_file_id"], step["reference_file_id"])
    }
    if decided_files & set(moved):
        raise ReviewBatchError("a file is both decided on and moved; split them into two batches")
    restores = {}
    for step in steps:
        for target in step.get("restore", ()):
            restores.setdefault(target["file_id"], target)
    merged = [file_id for step in steps if step["action"] == "merge" for file_id in step["raw_sha256"]]
    if len(merged) != len(set(merged)):
        raise ReviewBatchError("a file is in more than one merge")
    if set(merged) & (decided_files | set(moved) | set(restores)):
        raise ReviewBatchError("a merged file is also decided on, moved or restored; split the batch")
    # A file that holds the text a merge cuts out survives the whole batch.
    held = {file_id for step in steps for file_id in step.get("merge_holders", ())}
    disposed = {step["file_id"] for step in steps if step["action"] == "discard"} | {
        file_id for step in steps for file_id in step.get("merge_quarantine", ())}
    if held & (disposed | set(moved)):
        raise ReviewBatchError("a file that holds a merge's removed text is disposed or moved; split the batch")
    # An extract copies text out of a file that no other step of this batch
    # touches (dispose of the source in a later batch, once the copy is in).
    extracted = {step["extract_file_id"] for step in steps if step["action"] == "extract"}
    touched = set(moved) | decided_files | set(restores) | set(merged) | held | {
        step["keep_file_id"] for step in steps if step["action"] == "discard"}
    if extracted & touched:
        raise ReviewBatchError("a file an extract copies from is changed by another step; split the batch")
    targets += [step["extract_destination"] for step in steps if step["action"] == "extract"]
    destinations = targets + [target["destination"] for target in restores.values()] + [
        step["merge_destination"] for step in steps if step["action"] == "merge"
    ]
    if len(destinations) != len(set(destinations)):
        raise ReviewBatchError("two steps put files at the same destination")
    # Every discard keeps the other file of its relation, and that keep
    # survives the whole batch.
    discarded = {step["file_id"] for step in steps if step["action"] == "discard"}
    for step in steps:
        if step["action"] == "discard" and set(step["raw_sha256"]) <= discarded:
            raise ReviewBatchError(
                f"review {step['review_id']}: both files are discarded; one must be kept"
            )
        if step["action"] == "discard" and step["keep_file_id"] in discarded | set(merged):
            raise ReviewBatchError(
                f"review {step['review_id']}: the kept file is discarded or merged by another step"
            )
    handovers = [step for step in steps if step.get("handover")]
    if {step["keep_file_id"] for step in handovers} & decided_files:
        # The decision would change the kept file's variant before the
        # handover reads it, so the batch would stop half done (Pro C9).
        raise ReviewBatchError("a file that takes over a representative is also decided on; split the batch")
    keeps = [step["keep_file_id"] for step in handovers if step["handover"]["kind"] != "sole_member"]
    if len(keeps) != len(set(keeps)):
        raise ReviewBatchError("one kept file takes over more than one representative; split the batch")
    # Each handover changes the discarded file's variant; a sole-member
    # discard leaves the kept file's variant as it is, so several volumes may
    # go for one complete copy, but never for a variant another step changes.
    changed = [step["handover"]["variant_id"] for step in handovers]
    kept_variants = {step["handover"]["keep_variant_id"] for step in handovers if "keep_variant_id" in step["handover"]}
    if len(changed) != len(set(changed)) or kept_variants & set(changed):
        raise ReviewBatchError("two representative handovers touch the same variant; split the batch")
    purge = [{"review_id": step["review_id"], "file_id": step["file_id"],
              "name": Path(step["path"]).name, "size": step["size"],
              "keep_file_id": step["keep_file_id"], "keep_name": Path(step["keep_path"]).name,
              **({"handover": step["handover"]["kind"]} if step.get("handover") else {}),
              **({"supersedes": step["supersedes"]} if step.get("supersedes") else {})}
             for step in steps if step["action"] == "discard"]
    counts = {action: sum(step["action"] == action for step in steps) for action in STEP_ACTIONS}
    plan_sha = _plan_sha(steps)
    return {
        "kind": PLAN_KIND,
        "entries": steps,
        "counts": counts,
        "restores": sorted(restores.values(), key=lambda target: target["file_id"]),
        # Permanent deletion, approved with this plan (no undo after apply).
        "purge": purge,
        "purge_bytes": sum(item["size"] for item in purge),
        "action_count": len(steps),
        "plan_sha256": plan_sha,
        "confirm": f"--confirm-count {len(steps)} --confirm-plan-sha256 {plan_sha}",
    }


# An approved batch's plan and progress (stages done: decided, files,
# purged; merged/extracted/moved per review), kept until it finishes.
PROGRESS_KEY_PREFIX = "review_batch_run:"


def _progress_key(confirm_sha):
    return f"{PROGRESS_KEY_PREFIX}{confirm_sha}"


def batch_progress(conn, confirm_sha):
    """The recorded progress of an approved batch that stopped, or None."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (_progress_key(confirm_sha),)).fetchone()
    return json.loads(row["value"]) if row else None


def _save_progress(conn, confirm_sha, progress):
    """Record progress (opens a transaction unless the caller holds one)."""
    statement = ("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                 "value = excluded.value, updated_at = CURRENT_TIMESTAMP")
    value = json.dumps(progress, ensure_ascii=False, sort_keys=True)
    if conn.in_transaction:
        conn.execute(statement, (_progress_key(confirm_sha), value))
    else:
        with decision_store.transaction(conn):
            conn.execute(statement, (_progress_key(confirm_sha), value))


def _clear_progress(conn, confirm_sha):
    with decision_store.transaction(conn):
        conn.execute("DELETE FROM settings WHERE key = ?", (_progress_key(confirm_sha),))


def apply_plan(state_db, house_dir, temp_dir, plan, *, confirm_count, confirm_sha, index_path=None):
    """Re-plan under the roots lock, then record decisions; restore decided
    held files and quarantine discards (one actual run); purge the discards;
    adopt merges; write extracts; fill the accept inbox (in that order).

    The decisions and the approved plan are recorded together with the
    batch's progress (Pro C8). A batch that stops after them is resumed by
    running apply again with the same plan and confirmation: only the
    remaining stages run, each behind its own guards. A merge whose post-check
    is ``needs_review`` stops the batch there (``status: needs_review``).
    """
    if confirm_count != plan.get("action_count") or confirm_sha != plan.get("plan_sha256"):
        raise ReviewBatchError("confirmation does not match the plan")
    # The CLI passes strings; the managed purge and adoption take paths.
    state_db, house_dir, temp_dir = Path(state_db), Path(house_dir), Path(temp_dir)
    index_path = Path(index_path) if index_path else FILE_INDEX
    batch_label = f"review-batch-{confirm_sha[:12]}"
    with mutation_lock_for_roots(house_dir, temp_dir, "review-batch"):
        conn = decision_store.connect_state_db(state_db)
        try:
            progress = batch_progress(conn, confirm_sha)
            if progress is None:
                progress = _record_decisions(conn, temp_dir, house_dir, plan, confirm_count, confirm_sha,
                                             batch_label)
            fresh = progress.pop("fresh", False)
            current = progress["plan"]
            entries = current["entries"]
            discards = [step for step in entries if step["action"] == "discard"]
            if "files" not in progress["done"]:
                backup = Path(progress["backup"]) if fresh else \
                    decision_store.managed_cli_preflight(conn, "review-batch")
                restored, quarantined = _managed_run(state_db, house_dir, temp_dir, conn, backup,
                                                     current["restores"], discards, batch_label)
                progress["restored"] += restored
                progress["quarantined"].update(quarantined)
                progress["done"].append("files")
                _save_progress(conn, confirm_sha, progress)
        finally:
            conn.close()
        if "purged" not in progress["done"]:
            progress["purged"] += _purge_discards(state_db, house_dir, temp_dir, discards,
                                                  progress["quarantined"])
            _mark(state_db, confirm_sha, progress, "purged")
        for step in entries:
            if step["action"] != "merge" or step["review_id"] in progress["merged_reviews"]:
                continue
            result = _adopt_merge(state_db, house_dir, temp_dir, index_path, step)
            progress["merged"].append(result)
            progress["merged_reviews"].append(step["review_id"])
            _mark(state_db, confirm_sha, progress, None)
            if result["status"] != "succeeded":
                # Stop before anything else moves: the merge needs a look.
                return _result(progress, status="needs_review")
        for step in entries:
            if step["action"] == "extract" and step["review_id"] not in progress["extracted_reviews"]:
                progress["extracted"].append(_write_extract(step))
                progress["extracted_reviews"].append(step["review_id"])
                _mark(state_db, confirm_sha, progress, None)
        for step in entries:
            if step["action"] != "accept" or step["review_id"] in progress["moved_reviews"]:
                continue
            source, destination = Path(step["path"]), Path(step["destination"])
            ensure_directory_nofollow(destination.parent)
            evidence = inspect_regular_file(source)
            if [evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns] != step["identity"] \
                    or evidence.sha256 != step["raw_sha256"][step["file_id"]]:
                raise ReviewBatchError(f"review {step['review_id']}: {source.name} changed before the move")
            # A rename keeps the inode, which is how the next Folderling run
            # claims the file as the tracked one (a copy would be refused).
            rename_exclusive(source, destination)
            progress["moved"].append({"review_id": step["review_id"], "action": step["action"],
                                      "destination": str(destination)})
            progress["moved_reviews"].append(step["review_id"])
            _mark(state_db, confirm_sha, progress, None)
        index = _refresh_index(state_db, house_dir, temp_dir, index_path, progress)
        conn = decision_store.connect_state_db(state_db)
        try:
            _clear_progress(conn, confirm_sha)
        finally:
            conn.close()
    result = _result(progress, status="succeeded")
    if index is not None:
        result["index"] = index
    return result


def _refresh_index(state_db, house_dir, temp_dir, index_path, progress):
    """Bring file_index.json up to the batch's changes (the caller holds the
    roots lock, which is reentrant).

    Decisions, handovers and quarantined house copies change the house
    projection. A stale index makes the next Folderling run give up the
    verified snapshot for a full house scan, so refresh it here as the web
    review actions do. A failure leaves the committed batch as it is and is
    reported; the next run then falls back to that full scan.
    """
    if not (progress["decision_ids"] or progress["quarantined"] or progress["restored"]):
        return None
    from types import SimpleNamespace

    from library_review import _refresh_after_change

    provider = SimpleNamespace(state_db=Path(state_db), house_dir=Path(house_dir),
                               temp_dir=Path(temp_dir), index_path=Path(index_path))
    refreshed = _refresh_after_change(provider, {}, "2단계 batch")
    return {key: value for key, value in refreshed.items() if not key.startswith("_job_")}


def _mark(state_db, confirm_sha, progress, stage):
    if stage:
        progress["done"].append(stage)
    conn = decision_store.connect_state_db(state_db)
    try:
        _save_progress(conn, confirm_sha, progress)
    finally:
        conn.close()


def _result(progress, *, status):
    restored, moved, extracted = progress["restored"], progress["moved"], progress["extracted"]
    return {
        "status": status,
        "backup": progress["backup"],
        "decision_ids": progress["decision_ids"],
        "human_reviews": progress.get("human_reviews", []),
        "restored": restored,
        "purged": progress["purged"],
        "released_bytes": sum(item["size"] for item in progress["purged"]),
        "merged": progress["merged"],
        "moved": moved,
        "extracted": extracted,
        "next": ("Check the merge's problems, then run apply again with the same plan to finish the batch."
                 if status != "succeeded" else
                 "Run Folderling once to take in the accepted, restored and extracted files."
                 if moved or restored or extracted else None),
    }


def _record_decisions(conn, temp_dir, house_dir, plan, confirm_count, confirm_sha, batch_label):
    """Re-plan, back up, and record the decisions with the batch's progress."""
    current = build_plan(conn, temp_dir, plan, house_dir=house_dir)
    if (current["action_count"], current["plan_sha256"]) != (confirm_count, confirm_sha):
        raise ReviewBatchError("the plan changed since it was approved; plan again")
    backup = decision_store.managed_cli_preflight(conn, "review-batch")
    # The verdicts are the AI's, approved as one batch: record them as
    # ``actor=user_approval`` (not a human decision), so a later
    # stage-3 sweep may judge the pair again, as for an approved
    # stage-3 relation.
    evidence = json.dumps({
        "actor": "user_approval", "source": "stage2_review_batch",
        "batch_id": batch_label,
        "plan_sha256": confirm_sha,
    }, ensure_ascii=False, sort_keys=True)
    merges = [step for step in current["entries"] if step["action"] == "merge"]
    decisions = []
    with decision_store.transaction(conn):
        # The next Folderling claim binds each inbox file to this file
        # ID and approved SHA, or stops (no silent new discard).
        review_actions.record_pending_batch_moves(conn, [
            {"destination": step["destination"], "file_id": step["file_id"],
             "raw_sha256": step["raw_sha256"][step["file_id"]],
             "action": step["action"], "batch_id": batch_label}
            for step in current["entries"] if step["action"] == "accept"
        ] + [
            # The next claim takes the extract only with these bytes.
            {"destination": step["extract_destination"], "file_id": None,
             "raw_sha256": step["extract_sha256"], "action": "extract", "batch_id": batch_label}
            for step in current["entries"] if step["action"] == "extract"
        ])
        if merges:
            _record_merge_opinions(conn, merges, batch_label, confirm_sha)
        for step in current["entries"]:
            if step["action"] != "decide":
                continue
            decision_id = decision_store.apply_decision(
                conn,
                review_id=step["review_id"],
                candidate_file_id=step["candidate_file_id"],
                reference_file_id=step["reference_file_id"],
                verdict=step["verdict"],
                variant_kind=step["variant_kind"],
                note=f"AI review batch (user approved): {step['reason']}",
            )
            # Same transaction: the decision never exists without its actor.
            conn.execute(
                "UPDATE decisions SET evidence_json = ? WHERE decision_id = ?",
                (evidence, decision_id),
            )
            decisions.append(decision_id)
        routed = []
        for step in current["entries"]:
            if step["action"] != "human":
                continue
            try:
                review_routing.record_batch_human_route(
                    conn, step["review_id"], expected_raw_sha256=step["raw_sha256"],
                    classification=step["classification"], reason=step["reason"],
                    evidence_path=step["evidence_path"], evidence_sha256=step["evidence_sha256"],
                    batch_id=batch_label)
            except (KeyError, ValueError, OSError) as exc:
                raise ReviewBatchError(f"review {step['review_id']}: {exc}") from exc
            routed.append(step["review_id"])
        progress = {
            "plan_sha256": confirm_sha, "plan": current, "backup": str(backup),
            "decision_ids": decisions, "human_reviews": routed, "done": ["decided"],
            "restored": [], "quarantined": {}, "purged": [],
            "merged": [], "merged_reviews": [], "extracted": [], "extracted_reviews": [],
            "moved": [], "moved_reviews": [],
        }
        # Same transaction: decisions never exist without the record that
        # lets the rest of the approved batch resume.
        _save_progress(conn, confirm_sha, progress)
    return {**progress, "fresh": True}


def _record_merge_opinions(conn, merges, batch_label, plan_sha):
    """The AI's merge_needed opinion on each base/donor pair, on the bytes it
    read (the merge adoption requires it; the caller holds a transaction)."""
    import policy_manifest
    import quarantine_pipeline

    batch_id = quarantine_pipeline.create_batch(
        conn, kind="quarantine_cleanup", tool_version=TOOL_VERSION,
        policy_version=policy_manifest.SWEEP_JUDGMENT_VERSION,
        scope={"source": "stage2_review_batch", "review_batch": batch_label, "plan_sha256": plan_sha,
               "review_ids": [step["review_id"] for step in merges]},
    )
    for step in merges:
        for left, right in step["merge_pairs"]:
            quarantine_pipeline.insert_assessment(
                conn, batch_id=batch_id, subject_kind="file_pair",
                left_file_id=left, right_file_id=right,
                left_raw_sha256=step["raw_sha256"][left], right_raw_sha256=step["raw_sha256"][right],
                verdict="merge_needed", reason=step["reason"],
                policy_version=policy_manifest.SWEEP_JUDGMENT_VERSION, tool_version=TOOL_VERSION,
            )


def _adopt_merge(state_db, house_dir, temp_dir, index_path, step):
    """Adopt one approved merge through the managed merge path, if it still
    adopts exactly what was approved (the roots lock is reentrant)."""
    import merge_candidates

    plan = merge_candidates.build_plan(state_db, step["build"], step["join_review"],
                                       temp_dir=temp_dir, house_dir=house_dir,
                                       supersedes=step.get("supersedes") or ())
    if merge_candidates.approval_identity(plan) != step["merge_identity"] or not plan["apply_available"]:
        raise ReviewBatchError(
            f"review {step['review_id']}: the merge changed after approval: {plan['blocked_reasons']}"
        )
    result = merge_candidates.adopt(state_db, step["build"], step["join_review"], house_dir=house_dir,
                                    temp_dir=temp_dir, index_path=index_path,
                                    plan_sha256=plan["plan_sha256"], supersedes=step.get("supersedes") or ())
    return {"review_id": step["review_id"], "status": result["status"], "problems": result["problems"],
            "new_file_id": result["new_file_id"], "destination": result["destination"],
            "quarantined": result["quarantined"], "kept": result["kept"]}


def _managed_run(state_db, house_dir, temp_dir, conn, backup, restores, discards, batch_label):
    """One fresh actual run (the caller holds the roots lock): return decided
    held files to their origin (managed queue restore) and quarantine each
    discard against its kept house file, as approved (``cleared``)."""
    import dedup_mutations

    quarantined = {}
    for step in discards:
        # A resumed batch: this discard was quarantined before the stop.
        done = conn.execute(
            "SELECT i.operation_id FROM quarantine_items i JOIN operations o ON o.operation_id = i.operation_id "
            "WHERE o.file_id = ? AND o.action = 'user_quarantine' AND i.state_reason = ? "
            "ORDER BY i.operation_id DESC LIMIT 1",
            (step["file_id"], f"{DISCARD_REASON_PREFIX}{batch_label}"),
        ).fetchone()
        if done:
            quarantined[step["file_id"]] = done[0]
    discards = [step for step in discards if step["file_id"] not in quarantined]
    restores = [target for target in restores if conn.execute(
        "SELECT 1 FROM files WHERE file_id = ? AND active = 1 AND source = 'queue'",
        (target["file_id"],)).fetchone()]
    if not restores and not discards:
        return [], quarantined
    paths = [target["path"] for target in restores]
    for step in discards:
        paths += [p for p in (step["path"], step["keep_path"]) if p not in paths]
    decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir)
    run_id, _manifest = decision_store.prepare_actual_run(state_db, house_dir, temp_dir, manifest_paths=paths)
    restored = []
    quarantine_dir = Path(temp_dir).resolve() / "trash_bin" / DISCARD_QUARANTINE_SUBDIR
    try:
        for target in restores:
            decision_store.restore_committed_queue_file(conn, target["file_id"], run_id=run_id)
            restored.append(target)
        if discards:
            ensure_directory_nofollow(quarantine_dir)
        for step in discards:
            evidence = inspect_regular_file(step["path"])
            if [evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns] != step["identity"]:
                raise ReviewBatchError(f"review {step['review_id']}: the discarded file changed before deletion")
            handover = step.get("handover") or {}
            if handover.get("kind") == "handover":
                # The kept file joins the variant first; the quarantine then
                # moves the representative role to it together with the file.
                try:
                    representative_handover.attach(conn, handover["variant_id"], step["keep_file_id"])
                except representative_handover.HandoverRefused as exc:
                    raise ReviewBatchError(f"review {step['review_id']}: {exc}") from exc
            result = dedup_mutations.user_quarantine(
                conn, source_file_id=step["file_id"], keep_file_id=step["keep_file_id"],
                replacement_file_id=representative_handover.replacement(handover, step["keep_file_id"]),
                quarantine_dir=quarantine_dir, run_id=run_id, reason="review_batch_discard",
                quarantine_item_state={"state": "cleared", "actor": "user_approval", "batch_id": None,
                                       "reason": f"{DISCARD_REASON_PREFIX}{batch_label}"},
            )
            quarantined[step["file_id"]] = result["operation_id"]
        issues = decision_store.doctor_issues(conn, allowed_active_run_id=run_id)
        if issues:
            raise RuntimeError(f"doctor failed after restore/quarantine: {issues[0]['kind']}")
    except BaseException as exc:
        decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
        raise
    decision_store.finish_actual_run(conn, run_id, success=True)
    return restored, quarantined


def _purge_discards(state_db, house_dir, temp_dir, discards, quarantined):
    """Permanently delete the approved discards through the managed purge.

    The purge preview re-checks custody and the keep; this also binds each
    deleted file and its kept house copy to the SHAs the user approved. A
    purge that stops leaves the rest quarantined as approved (``cleared``),
    for the next quarantine cleanup.
    """
    import library_management

    approved = {
        quarantined[step["file_id"]]: (step["raw_sha256"][step["file_id"]],
                                       step["raw_sha256"][step["keep_file_id"]])
        for step in discards
    }
    if approved:
        conn = decision_store.connect_state_db_readonly(state_db)
        try:
            purged_before = {row[0] for row in conn.execute(
                f"SELECT operation_id FROM quarantine_items WHERE state = 'purged' AND operation_id IN "
                f"({','.join('?' * len(approved))})", sorted(approved))}
        finally:
            conn.close()
        approved = {op: shas for op, shas in approved.items() if op not in purged_before}

    def check(preview):
        for item in preview["items"]:
            discard_sha, keep_sha = approved[item["operation_id"]]
            if (item["evidence"] or {}).get("sha256") != discard_sha or \
                    (item["keep_evidence"] or {}).get("sha256") != keep_sha:
                raise ReviewBatchError(f"{item['name']}: the deleted or kept bytes differ from the approval")

    purged = []
    ids = sorted(approved)
    for start in range(0, len(ids), library_management.MAX_PURGE_BATCH):
        chunk = ids[start:start + library_management.MAX_PURGE_BATCH]
        preview = library_management.purge_preview(state_db, operation_ids=chunk)
        if not preview["apply_available"]:
            raise ReviewBatchError("purge blocked after quarantine: " + ",".join(preview["blocked_reasons"]))
        result = library_management.apply_purge(
            state_db, house_dir=house_dir, temp_dir=temp_dir, operation_ids=chunk,
            confirm_count=preview["item_count"], confirm_plan_sha256=preview["plan_sha256"], revalidate=check,
        )
        if result.get("_job_state") == "needs_review":
            raise ReviewBatchError(f"purged, but Doctor reports {result.get('doctor_first_issue')}")
        purged.extend(result["purged"])
    return purged


def fill_read_shas(batch, items_doc):
    """Give each entry without ``raw_sha256`` the SHAs gathered for its review.

    The gathered SHAs are the bytes the AI read; the plan then refuses any file
    that changed since.
    """
    read = {
        item["review_id"]: {item[side]["file_id"]: item[side]["raw_sha256"] for side in ("left", "right")}
        for item in items_doc.get("items", ())
    }
    for entry in batch.get("entries", ()):
        if "raw_sha256" not in entry:
            if entry.get("review_id") not in read:
                raise ReviewBatchError(f"review {entry.get('review_id')}: not in the gathered items")
            entry["raw_sha256"] = dict(read[entry["review_id"]])
    return batch


def _read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


SUMMARY_KEYS = ("kind", "status", "counts", "action_count", "purge_bytes", "plan_sha256", "confirm",
                "decision_ids", "human_reviews", "released_bytes", "next")


def _write_json(payload, output):
    """The whole payload to a new private file (never overwritten, Pro C11);
    stdout gets only the counts and confirmation values."""
    if output:
        write_private_new(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", output)
    summary = {key: payload[key] for key in SUMMARY_KEYS if key in payload}
    for key in ("purge", "restores", "restored", "purged", "merged", "moved", "extracted"):
        if isinstance(payload.get(key), list):
            summary[f"{key}_count"] = len(payload[key])
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(STATE_DB))
    parser.add_argument("--house", default=str(HOUSE_DIR))
    parser.add_argument("--temp", default=str(TEMP_DIR))
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="validate an AI batch (read-only)")
    plan.add_argument("--batch", required=True)
    plan.add_argument("--items", help="review_evidence.py gather output: fills each entry's "
                      "raw_sha256 with the SHAs the AI read")
    plan.add_argument("--output")
    apply = sub.add_parser("apply", help="record decisions and fill the review inboxes")
    apply.add_argument("--plan", required=True)
    apply.add_argument("--confirm-count", required=True, type=int)
    apply.add_argument("--confirm-plan-sha256", required=True)
    apply.add_argument("--index", default=str(FILE_INDEX), help="house index a merge adoption refreshes")
    apply.add_argument("--output", help="new private file for the whole result (never overwritten)")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == "plan":
            conn = decision_store.connect_state_db_readonly(args.db)
            try:
                batch = _read_json(args.batch)
                if args.items:
                    fill_read_shas(batch, _read_json(args.items))
                _write_json(build_plan(conn, args.temp, batch, house_dir=args.house), args.output)
            finally:
                conn.close()
        else:
            result = apply_plan(
                args.db, args.house, args.temp, _read_json(args.plan),
                confirm_count=args.confirm_count, confirm_sha=args.confirm_plan_sha256,
                index_path=args.index,
            )
            _write_json(result, getattr(args, "output", None))
            if result["status"] != "succeeded":
                return 1
    except (ReviewBatchError, OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
