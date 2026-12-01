"""Schema-20 quarantine pipeline records: evidence, item states, AI opinions.

These helpers only append to the schema-20 tables (and move the
``quarantine_items`` projection through its event log). They never touch
files, fingerprints, operations or human ``decisions``. Callers own the
transaction: every helper requires ``conn.in_transaction``.
"""
from __future__ import annotations

import hashlib
import json
import uuid

from state_schema import QUARANTINE_ITEM_STATES, QUARANTINE_OPERATION_ACTIONS, QUARANTINE_TERMINAL_STATES

_ACTION_MARKS = ",".join("?" * len(QUARANTINE_OPERATION_ACTIONS))

PIPELINE_VERSION = "quarantine-pipeline-1"
LEGACY_ASSESSMENT_POLICY = "legacy-review-routing-1"
LEGACY_ASSESSMENT_TOOL = "review_routing-v1"
MAX_GAPS_JSON_CHARS = 65_536
FOLDER_STATES = {
    "user_approved_discard": ("cleared", "backfill:user_approved_discard_folder"),
    "AI_followup_originals": ("hold_merge", "backfill:ai_followup_originals_folder"),
}
_DISPOSAL = {"quarantine_purge": "purged", "user_quarantine_restore": "restored"}
_EVIDENCE_FIELDS = (
    "operation_id", "discard_file_id", "keep_file_id", "discard_fingerprint_id",
    "keep_fingerprint_id", "discard_raw_sha256", "keep_raw_sha256", "classification",
    "auditor_version", "configuration_hash", "pair_policy_version", "coordinate_mode",
    "keep_selection_policy", "forward_coverage_ppm", "forward_max_gap_chars", "forward_source_chars",
    "reverse_coverage_ppm", "reverse_max_gap_chars", "reverse_source_chars", "copy_selection_version",
    "copy_selection_action", "copy_selection_status", "copy_selection_preferred_role", "gaps_json",
    "evidence_source", "completeness",
)


def _require_transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError("quarantine pipeline writes require the caller's transaction")


def canonical_sha256(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def new_batch_id(kind: str) -> str:
    return f"{kind}-{uuid.uuid4().hex}"


def create_batch(conn, *, kind, tool_version, policy_version, scope=None, inventory_sha256=None,
                 db_identity=None, code_commit=None, batch_id=None, db_schema=None) -> str:
    _require_transaction(conn)
    batch_id = batch_id or new_batch_id(kind)
    if db_schema is None:
        db_schema = int(conn.execute("PRAGMA user_version").fetchone()[0])
    conn.execute(
        "INSERT INTO review_batches(batch_id, kind, scope_json, inventory_sha256, db_schema, "
        "db_identity_json, code_commit, tool_version, policy_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (batch_id, kind, json.dumps(scope or {}, sort_keys=True, ensure_ascii=False),
         inventory_sha256, int(db_schema), json.dumps(db_identity, sort_keys=True) if db_identity else None,
         code_commit, tool_version, policy_version),
    )
    return batch_id


def advance_watermark(conn, scope, *, detection_policy_version, batch_id, covered_ingest_operation_id):
    """Record that ``scope`` has covered ingests up to an operation ID.

    The trigger refuses to move backwards under one detection policy; a new
    policy starts a new line (a full sweep is due again).
    """
    _require_transaction(conn)
    row = conn.execute("SELECT * FROM recall_watermarks WHERE scope = ?", (scope,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO recall_watermarks(scope, detection_policy_version, last_batch_id, "
            "covered_ingest_operation_id) VALUES (?, ?, ?, ?)",
            (scope, detection_policy_version, batch_id, covered_ingest_operation_id or None))
        return
    if (row["detection_policy_version"] == detection_policy_version
            and (row["covered_ingest_operation_id"] or 0) >= (covered_ingest_operation_id or 0)):
        return  # already at or past this point under the same policy
    conn.execute(
        "UPDATE recall_watermarks SET detection_policy_version = ?, last_batch_id = ?, "
        "covered_ingest_operation_id = ?, updated_at = CURRENT_TIMESTAMP WHERE scope = ?",
        (detection_policy_version, batch_id, covered_ingest_operation_id or None, scope))


def finish_batch(conn, batch_id, *, result, report_path=None):
    _require_transaction(conn)
    cursor = conn.execute(
        "UPDATE review_batches SET finished_at = CURRENT_TIMESTAMP, result_json = ?, report_path = ? "
        "WHERE batch_id = ? AND finished_at IS NULL",
        (json.dumps(result, sort_keys=True, ensure_ascii=False), report_path, batch_id),
    )
    if cursor.rowcount != 1:
        raise RuntimeError(f"review batch is missing or already finished: {batch_id}")


def _event(conn, operation_id, from_state, to_state, *, reason, actor, batch_id=None,
           related_operation_id=None, assessment_id=None):
    conn.execute(
        "INSERT INTO quarantine_item_events(operation_id, from_state, to_state, reason, batch_id, "
        "actor, related_operation_id, assessment_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (operation_id, from_state, to_state, reason, batch_id, actor, related_operation_id, assessment_id),
    )


def insert_item(conn, operation_id, state, *, reason, actor, batch_id=None,
                related_operation_id=None, current_keep_file_id=None, lineage=None,
                last_assessment_id=None, state_reason=None):
    """Create the projection row for one quarantine operation (event first)."""
    _require_transaction(conn)
    if state not in QUARANTINE_ITEM_STATES:
        raise ValueError(f"invalid quarantine item state: {state}")
    _event(conn, operation_id, None, state, reason=reason, actor=actor, batch_id=batch_id,
           related_operation_id=related_operation_id, assessment_id=last_assessment_id)
    conn.execute(
        "INSERT INTO quarantine_items(operation_id, state, state_reason, current_keep_file_id, "
        "lineage_json, last_assessment_id) VALUES (?, ?, ?, ?, ?, ?)",
        (operation_id, state, state_reason or reason, current_keep_file_id,
         json.dumps(lineage, ensure_ascii=False) if lineage is not None else None,
         last_assessment_id),
    )


def transition_item(conn, operation_id, to_state, *, reason, actor, batch_id=None,
                    related_operation_id=None, assessment_id=None, expected_from=None,
                    current_keep_file_id=None):
    """Move one item to ``to_state``; returns the previous state.

    A missing projection row (an operation committed before schema 20 that
    the backfill could not see) fails closed rather than inventing history.
    """
    _require_transaction(conn)
    if to_state not in QUARANTINE_ITEM_STATES:
        raise ValueError(f"invalid quarantine item state: {to_state}")
    row = conn.execute(
        "SELECT state FROM quarantine_items WHERE operation_id = ?", (operation_id,)
    ).fetchone()
    if row is None:
        raise RuntimeError(f"quarantine item is missing for operation {operation_id}")
    current = row[0]
    if current in QUARANTINE_TERMINAL_STATES:
        raise RuntimeError(f"quarantine item {operation_id} is already {current}")
    if expected_from is not None and current not in (
        (expected_from,) if isinstance(expected_from, str) else tuple(expected_from)
    ):
        raise RuntimeError(
            f"quarantine item {operation_id} is {current}, expected {expected_from}"
        )
    if current == to_state:
        if batch_id is not None or assessment_id is not None or related_operation_id is not None:
            # Re-affirmed by a batch/opinion: log it without a state change.
            _event(conn, operation_id, current, current, reason=reason, actor=actor, batch_id=batch_id,
                   related_operation_id=related_operation_id, assessment_id=assessment_id)
            if assessment_id is not None:
                conn.execute(
                    "UPDATE quarantine_items SET last_assessment_id = ?, updated_at = CURRENT_TIMESTAMP "
                    "WHERE operation_id = ?", (assessment_id, operation_id),
                )
        return current
    _event(conn, operation_id, current, to_state, reason=reason, actor=actor, batch_id=batch_id,
           related_operation_id=related_operation_id, assessment_id=assessment_id)
    conn.execute(
        "UPDATE quarantine_items SET state = ?, state_reason = ?, "
        "current_keep_file_id = COALESCE(?, current_keep_file_id), "
        "last_assessment_id = COALESCE(?, last_assessment_id), updated_at = CURRENT_TIMESTAMP "
        "WHERE operation_id = ?",
        (to_state, reason, current_keep_file_id, assessment_id, operation_id),
    )
    return current


def _bounded_gaps_json(gaps):
    if not gaps:
        return None
    kept = list(gaps)
    while kept:
        text = json.dumps(kept, sort_keys=True, ensure_ascii=False)
        if len(text) <= MAX_GAPS_JSON_CHARS:
            return text
        kept = kept[: len(kept) // 2]
    return json.dumps([{"truncated": True, "gap_count": len(gaps)}])


def evidence_row(operation, *, keep_raw_sha256, summary=None, source=None, completeness=None):
    """Build one immutable evidence row from an operation and evidence summary."""
    summary = summary or {}
    # A review row that only carries a human/AI note is not machine evidence.
    if not (summary.get("machine_record") or summary.get("forward_coverage")
            or summary.get("reverse_coverage") or summary.get("copy_selection_version")
            or summary.get("normalized_equal")):
        summary = {}
    forward = summary.get("forward_coverage") or {}
    reverse = summary.get("reverse_coverage") or {}
    has_machine = bool(summary)
    if source is None:
        source = summary.get("source") if summary.get("source") in ("review_items", "pair_cache") else (
            "commit" if summary else "none")
    classification = summary.get("classification")
    if operation["action"] == "exact_quarantine" and not classification:
        classification = "exact_raw_sha256"
    if completeness is None:
        completeness = "backfilled" if has_machine or operation["action"] == "exact_quarantine" else "missing"
    elif completeness == "auto":
        completeness = completeness_for(summary)
    row = {
        "operation_id": operation["operation_id"],
        "discard_file_id": operation["file_id"],
        "keep_file_id": operation["keep_file_id"],
        "discard_fingerprint_id": operation["expected_fingerprint_id"],
        "keep_fingerprint_id": operation["expected_keep_fingerprint_id"],
        "discard_raw_sha256": operation["source_sha256"],
        "keep_raw_sha256": keep_raw_sha256,
        "classification": classification,
        "auditor_version": summary.get("auditor_version"),
        "configuration_hash": summary.get("configuration_hash"),
        "pair_policy_version": summary.get("ordered_body_version") or summary.get("pair_policy_version"),
        "coordinate_mode": summary.get("coordinate_mode"),
        "keep_selection_policy": summary.get("keep_selection_policy"),
        "forward_coverage_ppm": forward.get("coverage_ppm"),
        "forward_max_gap_chars": forward.get("max_unmatched_chars"),
        "forward_source_chars": forward.get("source_chars"),
        "reverse_coverage_ppm": reverse.get("coverage_ppm"),
        "reverse_max_gap_chars": reverse.get("max_unmatched_chars"),
        "reverse_source_chars": reverse.get("source_chars"),
        "copy_selection_version": summary.get("copy_selection_version"),
        "copy_selection_action": summary.get("copy_selection_action"),
        "copy_selection_status": summary.get("copy_selection_status"),
        "copy_selection_preferred_role": summary.get("preferred_role"),
        "gaps_json": _bounded_gaps_json(summary.get("gaps")),
        "evidence_source": source,
        "completeness": completeness,
    }
    return row


def record_evidence(conn, row):
    _require_transaction(conn)
    values = {key: row.get(key) for key in _EVIDENCE_FIELDS}
    values["evidence_sha256"] = canonical_sha256(values)
    columns = list(values)
    conn.execute(
        f"INSERT INTO quarantine_evidence({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        [values[c] for c in columns],
    )
    return values["evidence_sha256"]


def insert_assessment(conn, *, batch_id, subject_kind, left_file_id, right_file_id,
                      left_raw_sha256, right_raw_sha256, verdict, reason, policy_version,
                      tool_version, operation_id=None, preferred_file_id=None,
                      read_ranges=None, machine_evidence_sha256=None, evidence_path=None,
                      evidence_sha256=None, legacy_route=None, legacy=None, created_at=None):
    _require_transaction(conn)
    cursor = conn.execute(
        "INSERT INTO ai_assessments(batch_id, subject_kind, operation_id, left_file_id, right_file_id, "
        "left_raw_sha256, right_raw_sha256, verdict, legacy_route, preferred_file_id, reason, "
        "read_ranges_json, machine_evidence_sha256, evidence_path, evidence_sha256, policy_version, "
        "tool_version, legacy_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))",
        (batch_id, subject_kind, operation_id, left_file_id, right_file_id, left_raw_sha256,
         right_raw_sha256, verdict, legacy_route, preferred_file_id, reason,
         json.dumps(read_ranges, ensure_ascii=False) if read_ranges is not None else None,
         machine_evidence_sha256, evidence_path, evidence_sha256, policy_version, tool_version,
         json.dumps(legacy, sort_keys=True, ensure_ascii=False) if legacy is not None else None,
         created_at),
    )
    return cursor.lastrowid


def completeness_for(summary):
    """Commit-time completeness.

    ``full`` only when both directions pass the ordered-body identity rule
    and the copy selection actually compared (or the bodies are equal);
    otherwise ``one_direction`` (some coverage) or ``missing``.
    """
    import quarantine_review

    if not summary:
        return "missing"
    forward = summary.get("forward_coverage")
    reverse = summary.get("reverse_coverage")
    if (quarantine_review._bidirectional(summary)
            and quarantine_review._valid_copy_selection(summary)):
        return "full"
    return "one_direction" if forward or reverse else "missing"


def quarantine_folder(path):
    parts = str(path or "").split("/")
    if "trash_bin" in parts:
        index = parts.index("trash_bin")
        if index + 1 < len(parts) - 1:
            return parts[index + 1]
    return None


# Where explicit human discards land (web management, review inbox, human
# same-content quarantine). After the schema-20 cutoff these are human
# decisions that take precedence over any AI judgment.
HUMAN_DISCARD_FOLDERS = frozenset({"user_approved_discard", "user_discard_quarantine", "human_quarantine"})
CUTOFF_SETTING = "quarantine_pipeline_cutoff"


def record_cutoff(conn):
    """Mark the patch boundary: decisions/operations up to here are pre-patch.

    Pre-patch human relations (many were AI calls recorded as human) are
    re-judged by the AI like any other evidence; later human decisions win.
    """
    _require_transaction(conn)
    cutoff = {
        "decision_id": int(conn.execute("SELECT COALESCE(MAX(decision_id), 0) FROM decisions").fetchone()[0]),
        "operation_id": int(conn.execute("SELECT COALESCE(MAX(operation_id), 0) FROM operations").fetchone()[0]),
    }
    conn.execute(
        "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(key) DO NOTHING",
        (CUTOFF_SETTING, json.dumps(cutoff, sort_keys=True)),
    )
    return pipeline_cutoff(conn)


def pipeline_cutoff(conn):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (CUTOFF_SETTING,)).fetchone()
    try:
        value = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        value = {}
    return {"decision_id": int(value.get("decision_id") or 0), "operation_id": int(value.get("operation_id") or 0)}


def is_human_decision(decision, cutoff):
    """A post-patch decision made by a person (not a pipeline batch approval)."""
    if int(decision["decision_id"]) <= cutoff["decision_id"]:
        return False
    try:
        evidence = json.loads(decision["evidence_json"] or "{}")
    except (TypeError, ValueError):
        evidence = {}
    return not (isinstance(evidence, dict) and evidence.get("actor") == "user_approval")


def initial_state(operation, *, revalidated=False, lineage_broken=False, writer=False):
    """Processing state of a quarantine operation before any AI read.

    ``writer`` marks a quarantine committed after the schema-20 cutoff: an
    explicit human discard then starts ``cleared`` as a human decision. The
    backfill (pre-patch) keeps the AI-judged rules. The folder is only a hint
    from the journaled destination; once the item exists its state is the
    source of truth.
    """
    folder = quarantine_folder(operation.get("quarantine_path"))
    if writer and (operation.get("action") == "human_quarantine" or folder in HUMAN_DISCARD_FOLDERS
                   or not operation.get("keep_file_id")):
        return "cleared", "human_decision"
    if lineage_broken:
        return "blocked", "lineage_broken"
    if revalidated:
        return "cleared", "user_approved_purge_revalidation"
    folder_state = FOLDER_STATES.get(folder)
    if folder_state:
        return folder_state[0], folder_state[1].split(":", 1)[1]
    if not operation.get("keep_file_id"):
        # Explicit user discards (management delete, review action, folder
        # quarantine) have no keep for an AI to compare against.
        return "cleared", "user_discard_without_keep"
    return "pending_ai", "awaiting_ai_review"


_CHILD_TRANSITIONS = {
    "quarantine_purge": "purged",
    "user_quarantine_restore": "restored",
    "user_approved_purge_revalidation": "cleared",
}


def pipeline_enabled(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quarantine_items'"
    ).fetchone() is not None


def record_item_state_intent(conn, operation_id, item_state):
    """Persist the approved initial state of a quarantine before it commits.

    A crash between the move and the commit is resumed by recovery without
    the caller; the commit hook then reads the state from here.
    """
    _require_transaction(conn)
    conn.execute(
        "INSERT INTO quarantine_intents(kind, operation_id, batch_id, assessment_id, payload_json) "
        "VALUES ('item_state', ?, ?, ?, ?)",
        (operation_id, item_state.get("batch_id"), item_state.get("assessment_id"),
         json.dumps(dict(item_state), sort_keys=True, ensure_ascii=False)),
    )


def _item_state_intent(conn, operation_id):
    row = conn.execute(
        "SELECT payload_json FROM quarantine_intents WHERE kind = 'item_state' AND operation_id = ? "
        "ORDER BY intent_id DESC LIMIT 1", (operation_id,),
    ).fetchone()
    return json.loads(row[0]) if row else None


def record_replacement_intent(conn, entry, *, batch_id):
    """Persist an approved preferred-copy replacement before its first move."""
    _require_transaction(conn)
    payload = {k: entry[k] for k in (
        "operation_id", "discard_file_id", "discard_raw_sha256", "keep_file_id", "keep_raw_sha256",
        "destination_rel", "evidence_sha256", "reason", "restore_operation_id")}
    cursor = conn.execute(
        "INSERT INTO quarantine_intents(kind, operation_id, batch_id, assessment_id, payload_json) "
        "VALUES ('replacement', ?, ?, ?, ?)",
        (entry["operation_id"], batch_id, entry.get("assessment_id"),
         json.dumps(payload, sort_keys=True, ensure_ascii=False)),
    )
    return cursor.lastrowid


def unfinished_replacements(conn, batch_id):
    """Replacements of this batch whose restore committed but whose displaced
    keep was never quarantined (crash between the two managed moves)."""
    marks = _ACTION_MARKS
    pending = []
    # Only the latest intent per operation counts.
    for row in conn.execute(
        "SELECT q.intent_id, q.operation_id, q.assessment_id, q.payload_json, i.state FROM quarantine_intents q "
        "JOIN quarantine_items i ON i.operation_id = q.operation_id "
        "WHERE q.kind = 'replacement' AND q.batch_id = ? AND q.intent_id = ("
        "  SELECT MAX(intent_id) FROM quarantine_intents l "
        "  WHERE l.kind = 'replacement' AND l.operation_id = q.operation_id) "
        "ORDER BY q.intent_id", (batch_id,),
    ).fetchall():
        payload = json.loads(row["payload_json"])
        if row["state"] != "restored":
            continue
        # The item must have been restored by this replacement's own restore
        # operation, not by a later manual (human) restore.
        restore = conn.execute(
            "SELECT 1 FROM operations WHERE operation_id = ? AND action = 'user_quarantine_restore' "
            "AND state = 'committed' AND parent_operation_id = ?",
            (payload.get("restore_operation_id"), row["operation_id"]),
        ).fetchone()
        if restore is None:
            continue
        done = conn.execute(
            f"SELECT 1 FROM operations WHERE state = 'committed' AND action IN ({marks}) "
            "AND file_id = ? AND keep_file_id = ? AND operation_id > ?",
            (*QUARANTINE_OPERATION_ACTIONS, payload["keep_file_id"], payload["discard_file_id"],
             payload["restore_operation_id"]),
        ).fetchone()
        if done is None:
            pending.append({"intent_id": row["intent_id"], "assessment_id": row["assessment_id"], **payload})
    return pending


def _record_committed_quarantine(conn, op, quarantine_evidence, item_state=None):
    if conn.execute(
        "SELECT 1 FROM quarantine_items WHERE operation_id = ?", (op["operation_id"],)
    ).fetchone():
        return {"operation_id": op["operation_id"], "created": False}
    keep_fp = conn.execute(
        "SELECT raw_sha256 FROM fingerprints WHERE fingerprint_id = ?",
        (op["expected_keep_fingerprint_id"],),
    ).fetchone() if op["expected_keep_fingerprint_id"] is not None else None
    keep_raw = keep_fp[0] if keep_fp else None
    if op["action"] == "exact_quarantine":
        # _exact_quarantine proves raw equality against the keep before the
        # move; the journal pins both SHAs.
        equal = bool(keep_raw) and op["source_sha256"] == keep_raw
        row = evidence_row(op, keep_raw_sha256=keep_raw, summary=quarantine_evidence,
                           source="commit", completeness="full" if equal else "missing")
    elif quarantine_evidence:
        row = evidence_row(op, keep_raw_sha256=keep_raw, summary=quarantine_evidence,
                           source="commit", completeness="auto")
    else:
        import quarantine_review

        # Derived from earlier auditor records, not proved at this commit.
        summary = quarantine_review.operation_pair_evidence(conn, op, keep_raw_sha256=keep_raw)
        row = evidence_row(op, keep_raw_sha256=keep_raw, summary=summary)
    evidence_sha256 = record_evidence(conn, row)
    if not item_state:
        item_state = _item_state_intent(conn, op["operation_id"])
    assessment_id = None
    if item_state:
        # The caller already holds the user's approval for this commit (e.g.
        # the copy displaced by an approved preferred-copy replacement).
        state, reason = item_state["state"], item_state["reason"]
        actor, batch_id = item_state.get("actor", "writer"), item_state.get("batch_id")
        assessment_id = item_state.get("assessment_id")
    else:
        state, reason = initial_state(op, writer=True)
        reason, actor, batch_id = f"writer:{reason}", "writer", None
    insert_item(conn, op["operation_id"], state, reason=reason, actor=actor, batch_id=batch_id,
                current_keep_file_id=op["keep_file_id"], lineage=[], last_assessment_id=assessment_id)
    # Items that deferred to the file just quarantined now defer to its keep.
    if op["keep_file_id"]:
        conn.execute(
            "UPDATE quarantine_items SET current_keep_file_id = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE current_keep_file_id = ? AND state NOT IN ('purged', 'restored') "
            "AND operation_id != ?",
            (op["keep_file_id"], op["file_id"], op["operation_id"]),
        )
    return {"operation_id": op["operation_id"], "created": True, "state": state,
            "completeness": row["completeness"], "evidence_sha256": evidence_sha256}


def on_operation_committed(conn, operation_id, *, quarantine_evidence=None, item_state=None):
    """Keep the schema-20 projection in step with one committed operation.

    Called by ``decision_store.transition_operation`` inside the same
    transaction as the ``committed`` state change, so a quarantine cannot
    commit without its evidence and item, including recovery resumes.
    """
    _require_transaction(conn)
    if not pipeline_enabled(conn):
        return None
    op = conn.execute("SELECT * FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
    if op is None:
        raise KeyError(operation_id)
    op = dict(op)
    if op["action"] in QUARANTINE_OPERATION_ACTIONS:
        return _record_committed_quarantine(conn, op, quarantine_evidence, item_state)
    to_state = _CHILD_TRANSITIONS.get(op["action"])
    if to_state is None or op["parent_operation_id"] is None:
        return None
    parent = conn.execute(
        "SELECT action FROM operations WHERE operation_id = ?", (op["parent_operation_id"],)
    ).fetchone()
    if parent is None or parent[0] not in QUARANTINE_OPERATION_ACTIONS:
        return None
    previous = transition_item(
        conn, op["parent_operation_id"], to_state, reason=f"writer:{op['action']}",
        actor="writer", related_operation_id=operation_id,
    )
    return {"operation_id": op["parent_operation_id"], "from": previous, "to": to_state}


def verify_projection(conn):
    """Every committed quarantine has an item; every unresolved item has evidence."""
    missing_items = conn.execute(
        f"SELECT COUNT(*) FROM operations o WHERE o.state = 'committed' AND o.action IN ({_ACTION_MARKS}) "
        "AND NOT EXISTS (SELECT 1 FROM quarantine_items i WHERE i.operation_id = o.operation_id)",
        QUARANTINE_OPERATION_ACTIONS,
    ).fetchone()[0]
    missing_evidence = conn.execute(
        "SELECT COUNT(*) FROM quarantine_items i WHERE i.state NOT IN ('purged', 'restored') "
        "AND NOT EXISTS (SELECT 1 FROM quarantine_evidence e WHERE e.operation_id = i.operation_id)"
    ).fetchone()[0]
    if conn.execute("SELECT 1 FROM settings WHERE key = ?", (CUTOFF_SETTING,)).fetchone() is None:
        # Without it every pre-patch decision would silently become human.
        raise RuntimeError("quarantine pipeline cutoff is not recorded")
    if missing_items or missing_evidence:
        raise RuntimeError(
            f"quarantine projection incomplete: {missing_items} operations without item, "
            f"{missing_evidence} unresolved items without evidence"
        )
    return {
        "quarantine_item_count": conn.execute("SELECT COUNT(*) FROM quarantine_items").fetchone()[0],
        "quarantine_evidence_count": conn.execute("SELECT COUNT(*) FROM quarantine_evidence").fetchone()[0],
    }


# ------------------------------------------------------------- backfill

def _is_sha(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _backfill_legacy_assessments(conn, batch_id, quarantine_ops):
    """Copy review_items.evidence_json.ai_review_assessment opinions verbatim."""
    by_pair = {}
    for op in quarantine_ops.values():
        if op["keep_file_id"]:
            by_pair.setdefault((op["file_id"], op["keep_file_id"]), []).append(op["operation_id"])
    known_files = {row[0] for row in conn.execute("SELECT file_id FROM files")}
    copied = skipped = 0
    latest_by_operation = {}
    for row in conn.execute(
        "SELECT review_id, candidate_file_id, reference_file_id, classification, state, "
        "evidence_json, updated_at FROM review_items "
        "WHERE evidence_json LIKE '%ai_review_assessment%' ORDER BY review_id"
    ).fetchall():
        try:
            assessment = json.loads(row["evidence_json"]).get("ai_review_assessment")
        except (TypeError, ValueError, AttributeError):
            assessment = None
        if not isinstance(assessment, dict):
            continue
        left, right = row["candidate_file_id"], row["reference_file_id"]
        shas = assessment.get("raw_sha256_by_file_id") or {}
        route = assessment.get("disposition")
        if (not _is_sha(shas.get(left)) or not _is_sha(shas.get(right))
                or route not in ("human", "preserve", "ai_followup", "resolved")
                or left not in known_files or right not in known_files):
            skipped += 1
            continue
        operations = by_pair.get((left, right)) or by_pair.get((right, left)) or []
        operation_id = max(operations) if operations else None
        evidence_sha = assessment.get("evidence_sha256")
        assessment_id = insert_assessment(
            conn, batch_id=batch_id,
            subject_kind="quarantine_op" if operation_id else "file_pair",
            operation_id=operation_id, left_file_id=left, right_file_id=right,
            left_raw_sha256=shas[left], right_raw_sha256=shas[right],
            verdict="legacy_route", legacy_route=route,
            reason=str(assessment.get("reason") or assessment.get("classification") or route),
            evidence_path=assessment.get("evidence_path"),
            evidence_sha256=evidence_sha if _is_sha(evidence_sha) else None,
            policy_version=LEGACY_ASSESSMENT_POLICY, tool_version=LEGACY_ASSESSMENT_TOOL,
            legacy={
                "review_id": row["review_id"], "review_state": row["state"],
                "review_classification": row["classification"],
                "classification": assessment.get("classification"),
                "run_id": assessment.get("run_id"),
                "inherited_from_review_id": assessment.get("inherited_from_review_id"),
                "files": assessment.get("files"),
            },
            created_at=row["updated_at"],
        )
        copied += 1
        if operation_id:
            latest_by_operation[operation_id] = assessment_id
    return copied, skipped, latest_by_operation


def backfill(conn, *, batch_id):
    """Create items for every committed quarantine operation and evidence for
    the undisposed ones, inside the caller's migration transaction."""
    import quarantine_review

    _require_transaction(conn)
    quarantine_ops = {
        row["operation_id"]: dict(row) for row in conn.execute(
            f"SELECT * FROM operations WHERE state = 'committed' AND action IN ({_ACTION_MARKS}) "
            "ORDER BY operation_id", QUARANTINE_OPERATION_ACTIONS,
        )
    }
    children = {}
    for row in conn.execute(
        "SELECT operation_id, parent_operation_id, action FROM operations "
        "WHERE parent_operation_id IS NOT NULL AND state = 'committed' ORDER BY operation_id"
    ):
        children.setdefault(row["parent_operation_id"], []).append(dict(row))

    copied, skipped, latest_assessment = _backfill_legacy_assessments(conn, batch_id, quarantine_ops)

    _, items = quarantine_review.build_items(conn, hash_files=False)
    undisposed = {item["operation_id"]: item for item in items}
    counts = {state: 0 for state in QUARANTINE_ITEM_STATES}
    evidence_counts = {}
    for op_id, op in quarantine_ops.items():
        kids = children.get(op_id, ())
        disposal = next((c for c in kids if c["action"] in _DISPOSAL), None)
        item = undisposed.get(op_id)
        lineage = None
        keep = None
        if disposal is not None:
            state, reason = _DISPOSAL[disposal["action"]], f"backfill:{disposal['action']}"
        elif item is None:  # pragma: no cover - build_items covers every undisposed op
            raise RuntimeError(f"undisposed quarantine operation was not analysed: {op_id}")
        else:
            state, reason = initial_state(
                op, revalidated=item["purge_revalidated"],
                lineage_broken=bool({"lineage_broken", "lineage_cycle"} & set(item["reasons"])),
            )
            reason = f"backfill:{reason}"
            lineage = item["lineage"]
            keep = (item.get("current_keep") or {}).get("file_id")
        insert_item(
            conn, op_id, state, reason=reason, actor="migration", batch_id=batch_id,
            related_operation_id=disposal["operation_id"] if disposal else None,
            current_keep_file_id=keep, lineage=lineage,
            last_assessment_id=latest_assessment.get(op_id),
        )
        counts[state] += 1
        if item is not None:
            keep_raw = item["keep"].get("recorded_raw_sha256")
            row = evidence_row(op, keep_raw_sha256=keep_raw, summary=item.get("recorded_keep_evidence"))
            record_evidence(conn, row)
            evidence_counts[row["completeness"]] = evidence_counts.get(row["completeness"], 0) + 1
    return {
        "quarantine_operation_count": len(quarantine_ops),
        "item_count": len(quarantine_ops),
        "item_states": {k: v for k, v in counts.items() if v},
        "undisposed_count": len(undisposed),
        "evidence_count": sum(evidence_counts.values()),
        "evidence_completeness": evidence_counts,
        "legacy_assessments_copied": copied,
        "legacy_assessments_skipped": skipped,
    }
