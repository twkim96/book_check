"""Stage 2: carry out an approved AI batch on open review relations.

The AI reads open (held) review relations and writes a batch of steps.  This
command turns the batch into a plan bound to the current raw SHA of both
files of every relation, and after the user confirms the plan's count and SHA
it performs exactly what a person would do by hand:

* ``decide``: record a final relation verdict (``dedup_decisions.py decide``);
  a held (queue) file of the relation is returned to where it was held from
  in the same approval, so the next run takes it in;
* ``discard``: move the file into ``txt_temp/review_actions/delete/``;
* ``accept``: move a temp/queue file into ``txt_temp/review_actions/house/``.

The moves are claimed and executed by the next Folderling run through the
managed review-action path (backup, manifest, journal, Doctor).  This command
never quarantines, ingests or unlinks a book itself.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import decision_store
import review_actions
from mutation_io import (
    ensure_directory_nofollow,
    inspect_regular_file,
    mutation_lock_for_roots,
    rename_exclusive,
)
from project_paths import HOUSE_DIR, STATE_DB, TEMP_DIR
from state_schema import FINAL_VERDICTS


BATCH_KIND = "open_review_batch"
PLAN_KIND = "open_review_plan"
STEP_ACTIONS = ("decide", "discard", "accept")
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


def _check_step(conn, temp_dir, entry):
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
        files[file_id] = row

    step = {
        "review_id": review_id,
        "action": action,
        "raw_sha256": {file_id: expected[file_id] for file_id in sorted(pair)},
        "reason": str(entry["reason"]).strip(),
    }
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
    if action == "discard":
        representative = conn.execute(
            "SELECT 1 FROM representatives WHERE file_id = ?", (file_id,)
        ).fetchone()
        if row["protected"] or representative:
            raise ReviewBatchError(f"{label}: {file_id} is protected or a representative")
    elif row["source"] not in ("temp", "queue"):
        raise ReviewBatchError(f"{label}: only a temp or queue file can be accepted")
    path = Path(row["canonical_path"])
    try:
        evidence = inspect_regular_file(path)
    except OSError as exc:
        raise ReviewBatchError(f"{label}: cannot read {path}: {exc}") from exc
    if evidence.sha256 != expected[file_id]:
        raise ReviewBatchError(f"{label}: {path.name} bytes differ from the recorded SHA")
    inbox = review_actions.action_directories(temp_dir)[
        "delete" if action == "discard" else "house"
    ]
    destination = inbox / path.name
    if destination.exists() or destination.is_symlink():
        raise ReviewBatchError(f"{label}: {destination} is already taken")
    step.update(
        file_id=file_id,
        path=str(path),
        destination=str(destination),
        identity=[evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns],
    )
    return step


def _plan_sha(steps):
    payload = json.dumps(steps, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_plan(conn, temp_dir, batch):
    """Validate an AI batch against the current DB and files (read-only)."""
    if not isinstance(batch, dict) or batch.get("kind") not in (BATCH_KIND, PLAN_KIND):
        raise ReviewBatchError(f"expected a {BATCH_KIND} document")
    entries = batch.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ReviewBatchError("the batch has no entries")
    steps = [_check_step(conn, temp_dir, entry) for entry in entries]
    moved = [step["file_id"] for step in steps if "file_id" in step]
    if len(moved) != len(set(moved)):
        raise ReviewBatchError("a file is moved by more than one step")
    targets = [step["destination"] for step in steps if "destination" in step]
    if len(targets) != len(set(targets)):
        raise ReviewBatchError("two steps move files to the same inbox name")
    decided = [step["review_id"] for step in steps if step["action"] == "decide"]
    if len(decided) != len(set(decided)):
        raise ReviewBatchError("a review is decided more than once")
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
    destinations = targets + [target["destination"] for target in restores.values()]
    if len(destinations) != len(set(destinations)):
        raise ReviewBatchError("two steps put files at the same destination")
    # Every discard keeps the other file of its relation.
    discarded = {step["file_id"] for step in steps if step["action"] == "discard"}
    for step in steps:
        if step["action"] == "discard" and set(step["raw_sha256"]) <= discarded:
            raise ReviewBatchError(
                f"review {step['review_id']}: both files are discarded; one must be kept"
            )
    counts = {action: sum(step["action"] == action for step in steps) for action in STEP_ACTIONS}
    plan_sha = _plan_sha(steps)
    return {
        "kind": PLAN_KIND,
        "entries": steps,
        "counts": counts,
        "restores": sorted(restores.values(), key=lambda target: target["file_id"]),
        "action_count": len(steps),
        "plan_sha256": plan_sha,
        "confirm": f"--confirm-count {len(steps)} --confirm-plan-sha256 {plan_sha}",
    }


def apply_plan(state_db, house_dir, temp_dir, plan, *, confirm_count, confirm_sha):
    """Re-plan under the roots lock, then record decisions and fill the inboxes."""
    if confirm_count != plan.get("action_count") or confirm_sha != plan.get("plan_sha256"):
        raise ReviewBatchError("confirmation does not match the plan")
    with mutation_lock_for_roots(house_dir, temp_dir, "review-batch"):
        conn = decision_store.connect_state_db(state_db)
        try:
            current = build_plan(conn, temp_dir, plan)
            if (current["action_count"], current["plan_sha256"]) != (confirm_count, confirm_sha):
                raise ReviewBatchError("the plan changed since it was approved; plan again")
            backup = decision_store.managed_cli_preflight(conn, "review-batch")
            # The verdicts are the AI's, approved as one batch: record them as
            # ``actor=user_approval`` (not a human decision), so a later
            # stage-3 sweep may judge the pair again, as for an approved
            # stage-3 relation.
            evidence = json.dumps({
                "actor": "user_approval", "source": "stage2_review_batch",
                "batch_id": f"review-batch-{confirm_sha[:12]}",
                "plan_sha256": confirm_sha,
            }, ensure_ascii=False, sort_keys=True)
            decisions = []
            with decision_store.transaction(conn):
                # The next Folderling claim binds each inbox file to this file
                # ID and approved SHA, or stops (no silent new discard).
                review_actions.record_pending_batch_moves(conn, [
                    {"destination": step["destination"], "file_id": step["file_id"],
                     "raw_sha256": step["raw_sha256"][step["file_id"]],
                     "action": step["action"], "batch_id": f"review-batch-{confirm_sha[:12]}"}
                    for step in current["entries"] if step["action"] != "decide"
                ])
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
            restored = _restore_held_files(state_db, house_dir, temp_dir, conn, backup,
                                           current["restores"])
        finally:
            conn.close()
        moved = []
        for step in current["entries"]:
            if step["action"] == "decide":
                continue
            source, destination = Path(step["path"]), Path(step["destination"])
            ensure_directory_nofollow(destination.parent)
            evidence = inspect_regular_file(source)
            if [evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns] != step["identity"]:
                raise ReviewBatchError(f"review {step['review_id']}: {source.name} changed before the move")
            # A rename keeps the inode, which is how the next Folderling run
            # claims the file as the tracked one (a copy would be refused).
            rename_exclusive(source, destination)
            moved.append({"review_id": step["review_id"], "action": step["action"],
                          "destination": str(destination)})
    return {
        "backup": str(backup),
        "decision_ids": decisions,
        "restored": restored,
        "moved": moved,
        "next": "Run Folderling once to process the review inboxes and restored files."
        if moved or restored else None,
    }


def _restore_held_files(state_db, house_dir, temp_dir, conn, backup, restores):
    """Return decided held files to their origin under one fresh actual run
    (the managed queue restore; the caller holds the roots lock)."""
    if not restores:
        return []
    decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir)
    run_id, _manifest = decision_store.prepare_actual_run(
        state_db, house_dir, temp_dir, manifest_paths=[target["path"] for target in restores],
    )
    restored = []
    try:
        for target in restores:
            decision_store.restore_committed_queue_file(conn, target["file_id"], run_id=run_id)
            restored.append(target)
        issues = decision_store.doctor_issues(conn, allowed_active_run_id=run_id)
        if issues:
            raise RuntimeError(f"doctor failed after restore: {issues[0]['kind']}")
    except BaseException as exc:
        decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
        raise
    decision_store.finish_actual_run(conn, run_id, success=True)
    return restored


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


def _write_json(payload, output):
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    if output:
        Path(output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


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
                _write_json(build_plan(conn, args.temp, batch), args.output)
            finally:
                conn.close()
        else:
            _write_json(apply_plan(
                args.db, args.house, args.temp, _read_json(args.plan),
                confirm_count=args.confirm_count, confirm_sha=args.confirm_plan_sha256,
            ), None)
    except (ReviewBatchError, OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
