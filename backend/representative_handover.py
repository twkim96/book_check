"""How a managed representative leaves the house for the copy that replaces it.

Shared by the stage-2 review batch (a discard) and merge adoption (an
original covered by a merged copy). The approved plan names the kind, so the
approval covers the role change:

``handover``
    The kept file is an unassigned, unprotected house file. It joins the
    representative's variant first (a valid state on its own: an extra
    managed member), then the quarantine moves the role and protection to it.
``transfer``
    The kept file is already a member of that variant; the quarantine moves
    the role to it.
``sole_member``
    The kept file represents another active variant of the same work and the
    leaving file is its variant's only active file. The quarantine deletes
    the role; that variant is left without files.

Anything else is refused: a protected file that is not a representative, a
representative that is not a managed house file, another work, other members
left behind, or a kept file whose own relationships are unresolved.
"""

from __future__ import annotations

import json

KEEP_APART_VERDICTS = ("same_work_distinct_variant", "distinct_work")


class HandoverRefused(RuntimeError):
    pass


def decisions_between(conn, a, b):
    """Active decisions that keep these two files (or their variants) apart.

    Returns ``(human, other)`` decision IDs. A person's decision is a
    post-patch one outside a pipeline approval, or any one a person made in
    the restore flow (``actor: local_user``), whenever it was made.
    """
    import quarantine_pipeline

    cutoff = quarantine_pipeline.pipeline_cutoff(conn)
    variants = [row[0] for row in conn.execute(
        "SELECT variant_id FROM files WHERE file_id IN (?, ?) AND variant_id IS NOT NULL", (a, b))]
    rows = conn.execute(
        "SELECT * FROM decisions WHERE active = 1 AND verdict IN (?, ?) AND ("
        "(left_file_id = ? AND right_file_id = ?) OR (left_file_id = ? AND right_file_id = ?)"
        + (" OR (left_variant_id = ? AND right_variant_id = ?) OR (left_variant_id = ? AND right_variant_id = ?)"
           if len(variants) == 2 else "") + ")",
        (*KEEP_APART_VERDICTS, a, b, b, a,
         *((variants[0], variants[1], variants[1], variants[0]) if len(variants) == 2 else ())),
    ).fetchall()
    human, other = [], []
    for row in rows:
        try:
            actor = (json.loads(row["evidence_json"] or "{}") or {}).get("actor")
        except (TypeError, ValueError, AttributeError):
            actor = None
        if is_person_decision(row, cutoff, actor=actor):
            human.append(row["decision_id"])
        else:
            other.append(row["decision_id"])
    return sorted(human), sorted(other)


def is_person_decision(row, cutoff, *, actor=None):
    """A person's decision: post-patch outside a pipeline approval, or made
    in the restore flow (``actor: local_user``) whenever it was made."""
    import quarantine_pipeline

    if actor is None:
        try:
            actor = (json.loads(row["evidence_json"] or "{}") or {}).get("actor")
        except (TypeError, ValueError, AttributeError):
            actor = None
    return actor == "local_user" or quarantine_pipeline.is_human_decision(row, cutoff)


def needs_handover(conn, row):
    """Whether this file leaves only through a representative handover."""
    representative = conn.execute(
        "SELECT 1 FROM representatives WHERE file_id = ?", (row["file_id"],)).fetchone()
    return bool(row["protected"] or representative or row["variant_id"] is not None
                or row["assignment_state"] == "managed")


def role(conn, leaving, keep):
    """The handover for ``leaving`` (a file row) replaced by ``keep``.

    ``keep`` has ``source``, ``variant_id``, ``assignment_state``,
    ``protected`` and either ``file_id`` or ``represents`` (the variant it
    represents, for a copy not ingested yet).
    """
    representative = conn.execute(
        "SELECT variant_id FROM representatives WHERE file_id = ?", (leaving["file_id"],)
    ).fetchone()
    if representative is None:
        if leaving["protected"]:
            raise HandoverRefused(f"{leaving['file_id']} is protected but not a representative")
        raise HandoverRefused(f"{leaving['file_id']} is a managed member but not a representative")
    if leaving["source"] != "house" or leaving["assignment_state"] != "managed":
        raise HandoverRefused("the representative is not a managed house file")
    variant_id = representative["variant_id"]
    if keep["source"] != "house":
        raise HandoverRefused("the kept file is not in the house yet")
    if keep["variant_id"] is None:
        if keep["assignment_state"] != "unassigned" or keep["protected"]:
            raise HandoverRefused("the kept file has an unresolved relationship")
        return {"kind": "handover", "variant_id": variant_id}
    if keep["variant_id"] == variant_id:
        return {"kind": "transfer", "variant_id": variant_id}
    keep_variant = conn.execute(
        "SELECT v.work_bucket_id, v.status, r.file_id AS representative FROM variants v "
        "LEFT JOIN representatives r ON r.variant_id = v.variant_id WHERE v.variant_id = ?",
        (keep["variant_id"],),
    ).fetchone()
    work = conn.execute("SELECT work_bucket_id FROM variants WHERE variant_id = ?", (variant_id,)).fetchone()
    represents = keep["represents"] if "represents" in keep else (
        keep["variant_id"] if keep_variant is not None and keep_variant["representative"] == keep["file_id"]
        else None)
    if keep_variant is None or keep_variant["status"] != "active" or represents != keep["variant_id"]:
        raise HandoverRefused("the kept file is a managed member but not its variant's representative")
    if keep_variant["work_bucket_id"] != work["work_bucket_id"]:
        raise HandoverRefused("the files belong to different managed works")
    others = conn.execute(
        "SELECT COUNT(*) FROM files WHERE variant_id = ? AND active = 1 AND file_id != ?",
        (variant_id, leaving["file_id"]),
    ).fetchone()[0]
    if others:
        raise HandoverRefused("the leaving representative's variant has other files")
    return {"kind": "sole_member", "variant_id": variant_id, "keep_variant_id": keep["variant_id"]}


def kept_after(keep, handover):
    """The kept file's state once ``handover`` has run (for planning the next one)."""
    if handover["kind"] == "handover":
        return {**keep, "variant_id": handover["variant_id"], "assignment_state": "managed",
                "protected": 1, "represents": handover["variant_id"]}
    if handover["kind"] == "transfer":
        return {**keep, "protected": 1, "represents": handover["variant_id"]}
    return keep


def attach(conn, variant_id, keep_file_id):
    """Join the kept file to the variant before the role moves to it (``handover``)."""
    import decision_store

    with decision_store.transaction(conn):
        attached = conn.execute(
            "UPDATE files SET variant_id = ?, assignment_state = 'managed', "
            "assignment_origin = 'human_decision' WHERE file_id = ? AND active = 1 "
            "AND source = 'house' AND variant_id IS NULL AND assignment_state = 'unassigned' "
            "AND protected = 0", (variant_id, keep_file_id))
        if attached.rowcount != 1:
            raise HandoverRefused("the kept file changed before the handover")


def replacement(handover, keep_file_id):
    """``user_quarantine``'s ``replacement_file_id`` for this handover."""
    return keep_file_id if handover and handover.get("kind") in ("handover", "transfer") else None
