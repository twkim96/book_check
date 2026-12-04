"""Quarantine cleanup (stage 2) queue and AI packets.

``queue`` and ``packet`` are read-only: the state DB is opened with
``mode=ro`` plus ``PRAGMA query_only`` and files are only opened for reading.
They collect, from the current schema, what an AI otherwise gathered by hand
for each undisposed quarantine operation: the journal row, current identity
and SHA, keep lineage up to the active keep, machine evidence, protection and
human relations, previous AI opinions and other quarantines of the same keep.
No result authorizes a disposal; execution stays on the managed paths.
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import unicodedata

from copy_selection import COPY_SELECTION_VERSION, UNIQUE_MATERIAL_KINDS
import quarantine_pipeline
from mutation_io import inspect_regular_file, opened_regular_file_nofollow
from text_preview import (
    ORDERED_BODY_MATCH_THRESHOLD_PPM,
    ORDERED_BODY_MAX_GAP_PPM,
    ORDERED_BODY_MIN_SOURCE_CHARS,
    strip_whitespace,
)
from state_repository import sqlite_file_uri

TOOL_VERSION = "quarantine-review-1"
# Major version gates reuse of recorded AI opinions (see design doc).
POLICY_VERSION = "quarantine-cleanup-1.1"
SUPPORTED_SCHEMA_VERSIONS = (19, 20)
QUARANTINE_ACTIONS = ("user_quarantine", "exact_quarantine", "human_quarantine")
# Items cleared only because they sit in trash_bin/user_approved_discard.
APPROVED_FOLDER_REASON = "user_approved_discard_folder"
# Item reasons written when an approved plan quarantined the copy.
APPROVED_REASON_PREFIXES = ("user_approval:sweep:", "user_approval:merge:", "user_approval:replaced_by_preferred_copy",
                            "user_approval:review_batch:")
HUMAN_DECISION_REASON = "human_decision"
DISPOSAL_ACTIONS = {
    "quarantine_purge": "purged",
    "user_quarantine_restore": "restored",
}
PURGE_REVALIDATION_ACTION = "user_approved_purge_revalidation"
AUTO_COPY_ACTIONS = ("policy_default", "prefer_copy", "normalized_equal")
# Incomplete or outdated machine evidence can be replaced by a fresh
# copy-selection run. Existing evidence of unique material still needs a read.
RECOMPUTABLE_REASONS = frozenset({
    "evidence_missing", "coverage_missing", "one_direction_evidence", "copy_selection_missing",
    "copy_selection_policy_changed",
})
HOLD_DISPOSITIONS = frozenset({"preserve", "ai_followup", "human"})
MAX_LINEAGE_DEPTH = 16
FOLDER_STATE_HINTS = {
    "user_approved_discard": "cleared",
    "AI_followup_originals": "hold_merge",
}
BLOCKING_REASONS = frozenset({
    "discard_row_missing", "discard_active", "discard_path_moved",
    "discard_missing", "discard_identity_changed", "discard_sha_changed",
    "discard_read_error", "lineage_broken", "lineage_cycle",
    "keep_missing", "keep_identity_changed", "keep_sha_changed",
    "keep_read_error",
})
_CHUNK = 500
_MACHINE_EVIDENCE_KEYS = (
    "left_raw_sha256", "right_raw_sha256", "left_normalized_sha256", "right_normalized_sha256",
    "ordered_body_checked", "ordered_body_coverage", "copy_selection", "copy_selection_diagnostic",
    "copy_selection_revalidated",
)
_INTERNAL_ITEM_KEYS = frozenset({"inventory", "recorded_keep_evidence"})


class QuarantineReviewError(RuntimeError):
    pass


def policy_major(version):
    """``quarantine-cleanup-1.0`` (or ``-1.0.3``) -> ``quarantine-cleanup-1``."""
    return str(version or "").partition(".")[0]


# ---------------------------------------------------------------- DB access

def open_readonly(db_path) -> sqlite3.Connection:
    """Open the state DB without any write capability.

    ``mode=ro`` never creates or checkpoints the WAL and ``query_only`` also
    rejects TEMP writes. A copy made with SQLite's backup API is preferred for
    long sessions; this connection is safe beside a running server.
    """
    path = Path(db_path)
    if not path.is_file():
        raise QuarantineReviewError(f"state DB does not exist: {path}")
    conn = sqlite3.connect(sqlite_file_uri(path.resolve(), "mode=ro"), uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        conn.close()
        raise QuarantineReviewError(
            f"unsupported state schema {version}; expected {SUPPORTED_SCHEMA_VERSIONS}"
        )
    return conn


def _db_identity(conn, db_path):
    info = os.stat(db_path)
    return {
        "path": str(Path(db_path).resolve()),
        "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
        "dev": info.st_dev, "ino": info.st_ino,
        "size": info.st_size, "mtime_ns": info.st_mtime_ns,
    }


def _chunks(values):
    values = list(values)
    for start in range(0, len(values), _CHUNK):
        yield values[start:start + _CHUNK]


def _rows_in(conn, sql_prefix, column, values, suffix=""):
    rows = []
    for chunk in _chunks(values):
        marks = ",".join("?" * len(chunk))
        rows.extend(conn.execute(f"{sql_prefix} {column} IN ({marks}) {suffix}", chunk))
    return rows


def _json(value):
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _canonical_sha(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


class _State:
    """One pass over the journal; lineage and children resolve in memory.

    ``operations`` has no index on ``parent_operation_id``/``file_id`` in
    schema 19, so correlated subqueries are avoided entirely.
    """

    def __init__(self, conn):
        self.conn = conn
        self.quarantine_ops = {}
        self.quarantine_ops_by_file = {}
        for row in conn.execute(
            f"SELECT * FROM operations WHERE state = 'committed' AND action IN "
            f"({','.join('?' * len(QUARANTINE_ACTIONS))}) ORDER BY operation_id", QUARANTINE_ACTIONS,
        ):
            row = dict(row)
            self.quarantine_ops[row["operation_id"]] = row
            self.quarantine_ops_by_file.setdefault(row["file_id"], []).append(row)
        self.children = {}
        for row in conn.execute(
            "SELECT operation_id, parent_operation_id, action, state, created_at "
            "FROM operations WHERE parent_operation_id IS NOT NULL AND state = 'committed'"
        ):
            self.children.setdefault(row["parent_operation_id"], []).append(dict(row))
        self._files = {}
        self._fingerprints = {}
        # Schema 20 keeps the processing state in quarantine_items; folder
        # names are only physical placement there.
        self.item_states = {}
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.cutoff = (quarantine_pipeline.pipeline_cutoff(conn) if "settings" in tables
                       else {"decision_id": 0, "operation_id": 0})
        self.commit_evidence = {}
        if "quarantine_evidence" in tables:
            self.commit_evidence = {
                row["operation_id"]: dict(row) for row in conn.execute(
                    "SELECT * FROM quarantine_evidence WHERE evidence_source = 'commit' "
                    "AND completeness != 'missing'"
                )
            }
        self.assessments = {}
        if "ai_assessments" in tables:
            for row in conn.execute(
                "SELECT * FROM ai_assessments WHERE subject_kind = 'quarantine_op' "
                "AND verdict != 'legacy_route' ORDER BY assessment_id"
            ):
                self.assessments.setdefault(row["operation_id"], []).append(dict(row))
        if "quarantine_items" in tables:
            self.item_states = {
                row[0]: {"state": row[1], "state_reason": row[2]}
                for row in conn.execute("SELECT operation_id, state, state_reason FROM quarantine_items")
            }

    def disposition(self, operation_id):
        for child in self.children.get(operation_id, ()):
            if child["action"] in DISPOSAL_ACTIONS:
                return DISPOSAL_ACTIONS[child["action"]], child["operation_id"]
        return None, None

    def undisposed(self):
        return [op for op_id, op in self.quarantine_ops.items() if self.disposition(op_id)[0] is None]

    def prefetch_files(self, file_ids):
        missing = [f for f in set(file_ids) if f and f not in self._files]
        for row in _rows_in(self.conn, "SELECT * FROM files WHERE", "file_id", missing):
            self._files[row["file_id"]] = dict(row)
        for file_id in missing:
            self._files.setdefault(file_id, None)

    def file(self, file_id):
        if file_id is None:
            return None
        if file_id not in self._files:
            self.prefetch_files([file_id])
        return self._files[file_id]

    def fingerprint(self, fingerprint_id):
        if fingerprint_id is None:
            return None
        if fingerprint_id not in self._fingerprints:
            row = self.conn.execute(
                "SELECT fingerprint_id, file_id, canonical_path, size, mtime_ns, dev, ino, "
                "raw_sha256, normalized_sha256, normalized_length, encoding, status, "
                "normalizer_version, fingerprint_version FROM fingerprints WHERE fingerprint_id = ?",
                (fingerprint_id,),
            ).fetchone()
            self._fingerprints[fingerprint_id] = dict(row) if row else None
        return self._fingerprints[fingerprint_id]

    def lineage(self, keep_file_id):
        """Follow quarantined keeps to the active house file they deferred to."""
        chain = []
        seen = set()
        current = keep_file_id
        while True:
            if current in seen:
                return chain, None, "lineage_cycle"
            seen.add(current)
            row = self.file(current)
            if row is None:
                return chain, None, "lineage_broken"
            if row["active"] and row["source"] == "house":
                return chain, current, None
            if len(chain) >= MAX_LINEAGE_DEPTH:
                return chain, None, "lineage_broken"
            ops = [
                op for op in self.quarantine_ops_by_file.get(current, ())
                if self.disposition(op["operation_id"])[0] != "restored"
            ]
            if not ops or not ops[-1]["keep_file_id"]:
                return chain, None, "lineage_broken"
            via = ops[-1]
            chain.append({
                "file_id": current, "active": bool(row["active"]), "source": row["source"],
                "via_operation_id": via["operation_id"], "next_keep_file_id": via["keep_file_id"],
            })
            current = via["keep_file_id"]


# ------------------------------------------------------------ file checks

def _file_check(row, fingerprint, *, expected_sha, hash_files, prefix, expected_path=None):
    """Compare a file row, its fingerprint and the bytes on disk."""
    reasons = []
    result = {
        "file_id": row["file_id"], "path": row["canonical_path"], "source": row["source"],
        "active": bool(row["active"]), "size": row["size"],
        "fingerprint_id": row["current_fingerprint_id"],
        "fingerprint_raw_sha256": fingerprint["raw_sha256"] if fingerprint else None,
        "encoding": fingerprint["encoding"] if fingerprint else None,
        "normalized_sha256": fingerprint["normalized_sha256"] if fingerprint else None,
        "normalized_length": fingerprint["normalized_length"] if fingerprint else None,
        "current_sha256": None, "hashed": False,
    }
    if expected_path is not None and row["canonical_path"] != expected_path:
        reasons.append(f"{prefix}_path_moved")
    path = row["canonical_path"]
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        reasons.append(f"{prefix}_missing")
        return result, reasons
    except OSError:
        reasons.append(f"{prefix}_read_error")
        return result, reasons
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    result["identity"] = list(identity)
    recorded = (row["dev"], row["ino"], row["size"], row["mtime_ns"])
    # A mount-wide st_dev change with the same inode/size/mtime is the known
    # APFS device drift. It is not a content change once the SHA is proved,
    # but managed mutation paths still require the one-button rebind first.
    device_only = identity != recorded and identity[1:] == recorded[1:]
    if identity != recorded and not device_only:
        reasons.append(f"{prefix}_identity_changed")
    if hash_files:
        try:
            evidence = inspect_regular_file(path)
        except (OSError, RuntimeError, ValueError):
            reasons.append(f"{prefix}_read_error")
            return result, reasons
        result["current_sha256"] = evidence.sha256
        result["hashed"] = True
        if (evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns) != identity:
            reasons.append(f"{prefix}_identity_changed")
        expected = [sha for sha in (expected_sha, result["fingerprint_raw_sha256"]) if sha]
        if any(sha != evidence.sha256 for sha in expected):
            reasons.append(f"{prefix}_sha_changed")
        if device_only:
            if expected and all(sha == evidence.sha256 for sha in expected):
                result["device_drift"] = {"recorded_dev": row["dev"], "current_dev": info.st_dev}
            else:
                # No recorded SHA proves these are the same bytes.
                reasons.append(f"{prefix}_identity_changed")
    else:
        if device_only:
            # Without hashing, a device change cannot be told from replacement.
            reasons.append(f"{prefix}_identity_changed")
        if expected_sha and result["fingerprint_raw_sha256"] and expected_sha != result["fingerprint_raw_sha256"]:
            reasons.append(f"{prefix}_sha_changed")
    return result, sorted(set(reasons))


def _effective_sha(check):
    return check["current_sha256"] or check["fingerprint_raw_sha256"]


# ---------------------------------------------------------------- evidence

def _bind(payload, *, default_side, row_fps, discard_fp_id, keep_fp_id, discard_raw, keep_raw):
    """Bind one stored record to the current pair: (discard side, verified).

    Returns None for a record about other bytes: any recorded raw-SHA pair
    that is not exactly the current (discard, keep) bytes in either order
    marks the record as stale, so it is never used as evidence.
    """
    recorded = []
    for container in (payload, payload.get("copy_selection") or {}, payload.get("copy_selection_diagnostic") or {}):
        if not isinstance(container, dict):
            continue
        left, right = container.get("left_raw_sha256"), container.get("right_raw_sha256")
        if left and right:
            recorded.append((left, right))
    if recorded and discard_raw and keep_raw:
        for left, right in recorded:
            if (left, right) == (discard_raw, keep_raw):
                return "left", True
            if (left, right) == (keep_raw, discard_raw):
                return "right", True
        return None
    if row_fps and discard_fp_id is not None and keep_fp_id is not None:
        if tuple(row_fps) == (discard_fp_id, keep_fp_id):
            return "left", True
        if tuple(row_fps) == (keep_fp_id, discard_fp_id):
            return "right", True
    return default_side, False


def _revalidated_side(proof, *, discard_file_id, keep_file_id, discard_raw, keep_raw):
    """Orientation of ``copy_selection_revalidated`` for the current pair.

    The ordered-body quarantine wrote it for (source → keep) of that move;
    a later quarantine of the same pair may run the other way.
    """
    source_raw, other_raw = proof.get("source_raw_sha256"), proof.get("keep_raw_sha256")
    if source_raw and other_raw and discard_raw and keep_raw:
        if (source_raw, other_raw) == (discard_raw, keep_raw):
            return "left"
        if (source_raw, other_raw) == (keep_raw, discard_raw):
            return "right"
        return None
    source_id, other_id = proof.get("source_file_id"), proof.get("keep_file_id")
    if (source_id, other_id) == (discard_file_id, keep_file_id):
        return "left"
    if (source_id, other_id) == (keep_file_id, discard_file_id):
        return "right"
    return None


def _coverage(entry):
    if not isinstance(entry, dict) or "coverage_ppm" not in entry:
        return None
    return {k: entry.get(k) for k in ("coverage_ppm", "max_unmatched_chars", "source_chars", "target_chars")}


def summarize_evidence(evidence, *, discard_side, source, extra=None):
    """Normalize one evidence record to discard→keep terms.

    ``discard_side`` must come from ``_bind`` (or be fixed by construction,
    e.g. a proof computed as (discard, keep)).
    """
    keep_side = "right" if discard_side == "left" else "left"
    copy, copy_kind = evidence.get("copy_selection"), "selection"
    if not isinstance(copy, dict):
        copy, copy_kind = evidence.get("copy_selection_diagnostic"), "diagnostic"
    copy = copy if isinstance(copy, dict) else None
    if copy is None:
        copy_kind = None
    forward = reverse = None
    if copy:
        forward = _coverage(copy.get(f"{discard_side}_to_{keep_side}"))
        reverse = _coverage(copy.get(f"{keep_side}_to_{discard_side}"))
    direction = evidence.get("ordered_body_direction")
    ordered = _coverage(evidence.get("ordered_body_coverage"))
    if ordered and direction in ("left_to_right", "right_to_left"):
        if direction == f"{discard_side}_to_{keep_side}":
            forward = forward or ordered
        else:
            reverse = reverse or ordered
    elif ordered and forward is None:
        forward = ordered
    left_norm, right_norm = evidence.get("left_normalized_sha256"), evidence.get("right_normalized_sha256")
    normalized_equal = bool(left_norm) and left_norm == right_norm
    if normalized_equal:
        full = {"coverage_ppm": 1_000_000, "max_unmatched_chars": 0}
        forward = forward or full
        reverse = reverse or full
    preferred = copy.get("preferred_side") if copy else None
    gaps = []
    for gap in (copy or {}).get("gaps") or ():
        if isinstance(gap, dict):
            gaps.append({
                **gap, "role": "discard" if gap.get("side") == discard_side else "keep",
            })
    summary = {
        "source": source,
        # Auditor/pair-cache output (as opposed to a human or AI note row).
        "machine_record": source in ("pair_cache", "commit", "computed_copy_selection") or any(
            key in evidence for key in _MACHINE_EVIDENCE_KEYS
        ),
        **(extra or {}),
        "classification": evidence.get("classification") or (extra or {}).get("classification"),
        "discard_side": discard_side,
        "forward_coverage": forward,
        "reverse_coverage": reverse,
        "normalized_equal": normalized_equal,
        "coordinate_mode": (evidence.get("ordered_body_coordinate") or {}).get("mode"),
        "keep_selection_policy": evidence.get("ordered_body_selection_policy"),
        "ordered_body_version": evidence.get("ordered_body_version"),
        "copy_selection_kind": copy_kind,
        "copy_selection_status": copy.get("status") if copy else None,
        "copy_selection_version": copy.get("version") if copy else None,
        "copy_selection_action": (copy.get("action") if copy else ("normalized_equal" if normalized_equal else None)),
        "copy_selection_reason": copy.get("reason") if copy else None,
        "preferred_role": (None if not preferred else "discard" if preferred == discard_side else "keep"),
        "gaps": gaps,
        "uninspected_material_gaps": (copy or {}).get("uninspected_material_gaps"),
    }
    return summary


def _sufficient(coverage):
    """The ordered-body identity rule (text_preview) on one direction."""
    if not coverage or (coverage.get("coverage_ppm") or 0) < ORDERED_BODY_MATCH_THRESHOLD_PPM:
        return False
    source_chars = coverage.get("source_chars")
    if source_chars is None:
        return True  # exact normalized equality or a commit-time proof
    if source_chars < ORDERED_BODY_MIN_SOURCE_CHARS:
        return False
    max_gap = coverage.get("max_unmatched_chars")
    return max_gap is None or max_gap <= max(2_048, source_chars * ORDERED_BODY_MAX_GAP_PPM // 1_000_000)


def _bidirectional(summary):
    return _sufficient(summary.get("forward_coverage")) and _sufficient(summary.get("reverse_coverage"))


def _valid_copy_selection(summary):
    return bool(summary.get("normalized_equal")) or (
        summary.get("copy_selection_version") is not None
        and summary.get("copy_selection_kind") == "selection"
        and summary.get("copy_selection_status") in (None, "compared")
    )


def _evidence_reasons(evidence):
    """Reasons an ordered-body quarantine still needs an AI read."""
    if evidence is None:
        return ["evidence_missing"]
    reasons = []
    if not _bidirectional(evidence):
        if evidence.get("forward_coverage"):
            reasons.append("one_direction_evidence")
        elif evidence.get("reverse_coverage"):
            # Machine proof points the other way (keep → discard).
            reasons.append("evidence_direction_reversed")
        else:
            reasons.append("coverage_missing")
    action = evidence.get("copy_selection_action")
    if evidence.get("copy_selection_kind") == "diagnostic":
        # A diagnostic is recorded when identity was NOT established.
        reasons.append("copy_selection_diagnostic_only")
    elif evidence.get("copy_selection_status") not in (None, "compared"):
        reasons.append("copy_selection_uncompared")
    if action is None:
        reasons.append("copy_selection_missing")
    elif action not in AUTO_COPY_ACTIONS:
        reasons.append(f"copy_selection_{action}")
    elif evidence.get("preferred_role") == "discard":
        reasons.append("copy_selection_prefers_discard")
    if (action in {"policy_default", "prefer_copy"}
            and evidence.get("copy_selection_version") != COPY_SELECTION_VERSION):
        reasons.append("copy_selection_policy_changed")
    if any(isinstance(gap, dict) and gap.get("role") == "discard"
           and gap.get("kind") in UNIQUE_MATERIAL_KINDS for gap in evidence.get("gaps") or ()):
        # The quarantined copy holds text the keep lacks (e.g. a unique
        # epilogue): never purge it on machine evidence alone.
        reasons.append("discard_unique_material")
    if evidence.get("source") == "pair_cache" and len(evidence.get("pair_cache_versions") or ()) > 1:
        reasons.append("evidence_version_ambiguous")
    if evidence.get("side_by_sha") is not True:
        reasons.append("evidence_side_unverified")
    return reasons


def _compute_copy_evidence(discard, keep):
    """Run copy selection in memory on the SHA-checked current bytes."""
    from copy_selection import assess_copy_pair
    from text_preview import NormalizationDeferred, TextAnalysisError, read_normalized_line_sequence
    try:
        left = read_normalized_line_sequence(discard["path"], discard.get("encoding") or "utf-8")
        right = read_normalized_line_sequence(keep["path"], keep.get("encoding") or "utf-8")
        computed = assess_copy_pair(left, right)
    except (NormalizationDeferred, TextAnalysisError, OSError, UnicodeDecodeError, ValueError, LookupError):
        # LookupError: a fingerprint label no codec reads (``lossless:<codec>``
        # for a text with escaped broken bytes); the item keeps its recorded
        # evidence instead of stopping the whole queue.
        return None
    # read_normalized_line_sequence pins identity across its own read; tie
    # that read to the identity whose bytes were hashed by the queue check.
    for check, seq in ((discard, left), (keep, right)):
        if not check.get("hashed") or [seq.dev, seq.ino, seq.size, seq.mtime_ns] != check.get("identity"):
            return None
    summary = summarize_evidence(
        {"copy_selection": computed}, discard_side="left", source="computed_copy_selection",
    )
    summary["side_by_sha"] = True
    summary["computed_on_sha256"] = {"discard": _effective_sha(discard), "keep": _effective_sha(keep)}
    return summary


def _evidence_rank(summary):
    return (
        summary.get("side_by_sha") is True,
        _valid_copy_selection(summary),
        bool(summary.get("normalized_equal")) or summary.get("copy_selection_version") == COPY_SELECTION_VERSION,
        _bidirectional(summary),
        summary.get("forward_coverage") is not None,
        summary.get("reverse_coverage") is not None,
        summary.get("source") == "commit",
        summary.get("against") == "recorded_keep",
        summary.get("source") == "review_items",
        summary.get("review_id") or 0,
    )


def summary_from_evidence_row(row):
    """A schema-20 commit-time evidence row as a ranked candidate."""
    def coverage(ppm, gap, chars):
        return None if ppm is None else {"coverage_ppm": ppm, "max_unmatched_chars": gap,
                                         "source_chars": chars}
    try:
        gaps = json.loads(row["gaps_json"]) if row["gaps_json"] else []
    except (TypeError, ValueError):
        gaps = []
    action = row["copy_selection_action"]
    return {
        "source": "commit", "machine_record": True, "side_by_sha": True, "against": "recorded_keep",
        "keep_file_id": row["keep_file_id"], "classification": row["classification"],
        "forward_coverage": coverage(row["forward_coverage_ppm"], row["forward_max_gap_chars"],
                                     row["forward_source_chars"]),
        "reverse_coverage": coverage(row["reverse_coverage_ppm"], row["reverse_max_gap_chars"],
                                     row["reverse_source_chars"]),
        "normalized_equal": action == "normalized_equal",
        "coordinate_mode": row["coordinate_mode"], "keep_selection_policy": row["keep_selection_policy"],
        "ordered_body_version": row["pair_policy_version"],
        "copy_selection_kind": "selection" if row["copy_selection_version"] else None,
        "copy_selection_status": row["copy_selection_status"],
        "copy_selection_version": row["copy_selection_version"], "copy_selection_action": action,
        "copy_selection_reason": None, "preferred_role": row["copy_selection_preferred_role"],
        "gaps": gaps if isinstance(gaps, list) else [], "uninspected_material_gaps": None,
        "evidence_sha256": row["evidence_sha256"],
        "bound_raw_sha256": {"discard": row["discard_raw_sha256"], "keep": row["keep_raw_sha256"]},
    }


def pair_candidates(review_rows, cache_rows, *, discard_file_id, discard_fp_id, discard_raw,
                    keep_file_id, keep_fp_id, keep_raw, target):
    """Every usable evidence candidate of one (discard, keep) pair.

    Records about other bytes are dropped; ``copy_selection_revalidated``
    is oriented by its own file IDs/SHAs and only used when it matches.
    """
    candidates = []
    pair = dict(discard_file_id=discard_file_id, keep_file_id=keep_file_id,
                discard_raw=discard_raw, keep_raw=keep_raw)
    for row in review_rows:
        payload = _json(row["evidence_json"])
        if not payload:
            continue
        base = {"review_id": row["review_id"], "review_state": row["state"],
                "classification": row["classification"], "against": target, "keep_file_id": keep_file_id}
        proof = payload.get("copy_selection_revalidated")
        if isinstance(proof, dict) and proof.get("version"):
            side = _revalidated_side(proof, **pair)
            if side is not None:
                candidates.append(summarize_evidence(
                    {"copy_selection": proof, "classification": payload.get("classification")},
                    discard_side=side, source="review_items",
                    extra={**base, "side_by_sha": True, "revalidated": True,
                           "bound_raw_sha256": ({"discard": discard_raw, "keep": keep_raw}
                               if proof.get("source_raw_sha256") and proof.get("keep_raw_sha256")
                               else None)}))
        record = {k: v for k, v in payload.items() if k != "copy_selection_revalidated"}
        if not record:
            continue
        default = "left" if row["candidate_file_id"] == discard_file_id else "right"
        # Stored as (candidate, reference) = (payload left, payload right).
        row_fps = (row.get("left_fingerprint_id"), row.get("right_fingerprint_id"))
        bound = _bind(record, default_side=default, row_fps=row_fps if all(row_fps) else None,
                      discard_fp_id=discard_fp_id, keep_fp_id=keep_fp_id,
                      discard_raw=discard_raw, keep_raw=keep_raw)
        if bound is None:
            continue
        side, verified = bound
        candidates.append(summarize_evidence(record, discard_side=side, source="review_items",
                                             extra={**base, "side_by_sha": verified,
                                                    "bound_raw_sha256": ({"discard": discard_raw, "keep": keep_raw}
                                                                         if verified else None)}))
    for row in cache_rows:
        payload = _json(row["evidence_json"])
        row_fps = (row["left_fingerprint_id"], row["right_fingerprint_id"])
        default = "left" if row["left_fingerprint_id"] == discard_fp_id else "right"
        bound = _bind(payload, default_side=default, row_fps=row_fps, discard_fp_id=discard_fp_id,
                      keep_fp_id=keep_fp_id, discard_raw=discard_raw, keep_raw=keep_raw)
        if bound is None:
            continue
        side, verified = bound
        candidates.append(summarize_evidence(payload, discard_side=side, source="pair_cache", extra={
            "classification": row["classification"], "auditor_version": row["auditor_version"],
            "configuration_hash": row["configuration_hash"], "completed": bool(row["completed"]),
            "side_by_sha": verified, "against": target, "keep_file_id": keep_file_id,
            "bound_raw_sha256": {"discard": discard_raw, "keep": keep_raw} if verified else None,
        }))
    return candidates


def operation_pair_evidence(conn, op, *, keep_raw_sha256):
    """Strongest machine evidence for one quarantine operation's recorded pair.

    Used at commit time (no bulk prefetch); the same ranking as ``queue``.
    """
    if not op.get("keep_file_id"):
        return None
    discard_fp = conn.execute(
        "SELECT raw_sha256 FROM fingerprints WHERE fingerprint_id = ?",
        (op["expected_fingerprint_id"],),
    ).fetchone()
    discard_raw = (discard_fp[0] if discard_fp else None) or op.get("source_sha256")
    review_rows = [dict(r) for r in conn.execute(
        "SELECT review_id, candidate_file_id, reference_file_id, left_fingerprint_id, right_fingerprint_id, "
        "classification, state, evidence_json FROM review_items "
        "WHERE (candidate_file_id = ? AND reference_file_id = ?) "
        "OR (candidate_file_id = ? AND reference_file_id = ?)",
        (op["file_id"], op["keep_file_id"], op["keep_file_id"], op["file_id"]),
    )]
    cache_rows = _pair_cache_rows(conn, op["expected_fingerprint_id"], op.get("expected_keep_fingerprint_id"))
    candidates = pair_candidates(
        review_rows, cache_rows, discard_file_id=op["file_id"], discard_fp_id=op["expected_fingerprint_id"],
        discard_raw=discard_raw, keep_file_id=op["keep_file_id"],
        keep_fp_id=op.get("expected_keep_fingerprint_id"), keep_raw=keep_raw_sha256, target="recorded_keep",
    )
    return max(candidates, key=_evidence_rank, default=None)


def _review_rows_for_pairs(conn, pairs):
    """All review rows (any state) for the given unordered file pairs."""
    wanted = {frozenset(p) for p in pairs if p[0] and p[1]}
    file_ids = {f for pair in wanted for f in pair}
    rows = {}
    for row in _rows_in(
        conn,
        "SELECT review_id, candidate_file_id, reference_file_id, left_fingerprint_id, "
        "right_fingerprint_id, classification, state, decision_id, evidence_json, "
        "created_at, updated_at FROM review_items WHERE",
        "candidate_file_id", file_ids,
    ):
        key = frozenset((row["candidate_file_id"], row["reference_file_id"]))
        if key in wanted:
            rows.setdefault(key, []).append(dict(row))
    for value in rows.values():
        value.sort(key=lambda r: r["review_id"], reverse=True)
    return rows


def _pair_cache_rows(conn, fp_a, fp_b, before=None):
    if fp_a is None or fp_b is None or fp_a == fp_b:
        return []
    left, right = sorted((fp_a, fp_b))
    rows = [dict(r) for r in conn.execute(
        "SELECT left_fingerprint_id, right_fingerprint_id, auditor_version, configuration_hash, "
        "classification, evidence_json, completed, created_at FROM pair_cache "
        "WHERE left_fingerprint_id = ? AND right_fingerprint_id = ? ORDER BY created_at DESC",
        (left, right),
    )]
    if before:
        earlier = [r for r in rows if (r["created_at"] or "") <= before]
        rows = earlier or rows
    return rows


def _legacy_assessments(review_rows, current_shas):
    found = []
    for row in review_rows:
        assessment = _json(row["evidence_json"]).get("ai_review_assessment")
        if not isinstance(assessment, dict):
            continue
        recorded = assessment.get("raw_sha256_by_file_id") or {}
        found.append({
            "location": "review_items.evidence_json.ai_review_assessment",
            "review_id": row["review_id"],
            "disposition": assessment.get("disposition"),
            "classification": assessment.get("classification"),
            "reason": assessment.get("reason"),
            "evidence_path": assessment.get("evidence_path"),
            "evidence_sha256": assessment.get("evidence_sha256"),
            "run_id": assessment.get("run_id"),
            "sha_match": bool(recorded) and all(
                recorded.get(file_id) == sha for file_id, sha in current_shas.items()
            ) and set(recorded) == set(current_shas),
        })
    return found


# ------------------------------------------------------------------ items

def _folder(op):
    path = op.get("quarantine_path") or ""
    parts = Path(path).parts
    if "trash_bin" in parts:
        index = parts.index("trash_bin")
        if index + 1 < len(parts) - 1:
            return parts[index + 1]
    return None


def _decisions_for(conn, file_ids):
    rows = _rows_in(
        conn,
        "SELECT decision_id, left_file_id, right_file_id, verdict, active, decided_at, evidence_json "
        "FROM decisions WHERE active = 1 AND",
        "left_file_id", file_ids,
    ) + _rows_in(
        conn,
        "SELECT decision_id, left_file_id, right_file_id, verdict, active, decided_at, evidence_json "
        "FROM decisions WHERE active = 1 AND",
        "right_file_id", file_ids,
    )
    unique = {row["decision_id"]: dict(row) for row in rows}
    return sorted(unique.values(), key=lambda r: r["decision_id"])


def _representative_files(conn, file_ids):
    return {
        row["file_id"] for row in _rows_in(
            conn, "SELECT file_id FROM representatives WHERE", "file_id", file_ids
        )
    }


def build_items(conn, *, hash_files=True, operation_ids=None, compute_copy_selection=False):
    state = _State(conn)
    targets = state.undisposed()
    if operation_ids is not None:
        wanted = set(operation_ids)
        targets = [op for op in state.quarantine_ops.values() if op["operation_id"] in wanted]
        missing = wanted - {op["operation_id"] for op in targets}
        if missing:
            raise QuarantineReviewError(
                f"not a committed quarantine operation: {sorted(missing)}"
            )
    state.prefetch_files(
        [op["file_id"] for op in targets] + [op["keep_file_id"] for op in targets]
    )
    items = []
    lineages = {}
    for op in targets:
        lineages[op["operation_id"]] = state.lineage(op["keep_file_id"]) if op["keep_file_id"] else ([], None, None)
    current_keeps = {lin[1] for lin in lineages.values() if lin[1]}
    all_files = {op["file_id"] for op in targets} | {op["keep_file_id"] for op in targets if op["keep_file_id"]} | current_keeps
    state.prefetch_files(all_files)
    pairs = [(op["file_id"], op["keep_file_id"]) for op in targets]
    pairs += [(op["file_id"], lineages[op["operation_id"]][1]) for op in targets]
    reviews = _review_rows_for_pairs(conn, pairs)
    decisions = _decisions_for(conn, all_files)
    representatives = _representative_files(conn, all_files)
    by_keep = {}
    for op in targets:
        by_keep.setdefault(lineages[op["operation_id"]][1] or op["keep_file_id"], []).append(op["operation_id"])
    for op in targets:
        items.append(_build_item(
            conn, state, op, lineages[op["operation_id"]], reviews, decisions,
            representatives, by_keep, hash_files=hash_files,
            compute_copy_selection=compute_copy_selection and hash_files,
        ))
    return state, items


def _build_item(conn, state, op, lineage, reviews, decisions, representatives, by_keep, *,
                hash_files, compute_copy_selection=False):
    reasons = []
    op_id = op["operation_id"]
    disposition, disposition_op = state.disposition(op_id)
    revalidated = any(c["action"] == PURGE_REVALIDATION_ACTION for c in state.children.get(op_id, ()))
    folder = _folder(op)
    item = {
        "operation_id": op_id, "action": op["action"], "run_id": op["run_id"],
        "created_at": op["created_at"], "folder": folder,
        "disposition": disposition, "disposition_operation_id": disposition_op,
        "purge_revalidated": revalidated,
        "state_hint": (
            disposition or ("cleared" if revalidated else FOLDER_STATE_HINTS.get(folder, "pending_ai"))
        ),
    }
    recorded_state = state.item_states.get(op_id)
    if recorded_state is not None:
        item["state_hint"] = recorded_state["state"]
        item["state_reason"] = recorded_state["state_reason"]
        item["state_source"] = "quarantine_items"
    else:
        item["state_source"] = "derived"
    discard_row = state.file(op["file_id"])
    discard_fp = state.fingerprint(op["expected_fingerprint_id"])
    expected_discard_sha = op.get("destination_sha256") or op.get("source_sha256")
    if discard_row is None:
        reasons.append("discard_row_missing")
        discard = {"file_id": op["file_id"]}
    else:
        if discard_row["active"]:
            reasons.append("discard_active")
        discard, discard_reasons = _file_check(
            discard_row, state.fingerprint(discard_row["current_fingerprint_id"]),
            expected_sha=expected_discard_sha, hash_files=hash_files and disposition is None,
            prefix="discard", expected_path=op["quarantine_path"] if disposition is None else None,
        )
        if disposition is None:
            reasons.extend(discard_reasons)
        if discard_row["current_fingerprint_id"] != op["expected_fingerprint_id"]:
            discard["operation_fingerprint_id"] = op["expected_fingerprint_id"]
    discard["operation_sha256"] = expected_discard_sha
    discard["operation_fingerprint_raw_sha256"] = discard_fp["raw_sha256"] if discard_fp else None
    discard["source_path"] = op["source_path"]
    item["discard"] = discard
    discard_sha = (discard.get("current_sha256") or discard.get("fingerprint_raw_sha256")
                   or expected_discard_sha)

    chain, current_keep_id, lineage_error = lineage
    recorded_keep_fp = state.fingerprint(op["expected_keep_fingerprint_id"])
    item["keep"] = {
        "recorded_file_id": op["keep_file_id"],
        "recorded_fingerprint_id": op["expected_keep_fingerprint_id"],
        "recorded_raw_sha256": recorded_keep_fp["raw_sha256"] if recorded_keep_fp else None,
    }
    item["lineage"] = chain
    item["lineage_depth"] = len(chain)
    keep_sha = None
    keep_check = None
    if not op["keep_file_id"]:
        reasons.append("no_keep_recorded")
    elif lineage_error:
        reasons.append(lineage_error)
    else:
        keep_row = state.file(current_keep_id)
        keep_check, keep_reasons = _file_check(
            keep_row, state.fingerprint(keep_row["current_fingerprint_id"]),
            expected_sha=None, hash_files=hash_files and disposition is None, prefix="keep",
        )
        if disposition is None:
            reasons.extend(keep_reasons)
        keep_check["protected"] = bool(keep_row["protected"])
        keep_check["representative"] = current_keep_id in representatives
        keep_check["variant_id"] = keep_row["variant_id"]
        keep_sha = _effective_sha(keep_check)
        if chain:
            reasons.append("lineage_depth")
        elif (keep_row["current_fingerprint_id"] != op["expected_keep_fingerprint_id"]
              and item["keep"]["recorded_raw_sha256"] != keep_sha):
            reasons.append("keep_changed_since_quarantine")
    item["current_keep"] = keep_check

    # Evidence: every review row and pair-cache row of the recorded pair (and
    # of the current keep when the lineage moved), ranked by strength. A later
    # human/restore review row without machine coverage must not hide the
    # ordered-body row that approved the move.
    candidates = []
    pair_reviews = reviews.get(frozenset((op["file_id"], op["keep_file_id"])), []) if op["keep_file_id"] else []
    discard_raw = (discard_fp["raw_sha256"] if discard_fp else None) or expected_discard_sha
    keep_targets = [(op["keep_file_id"], op["expected_keep_fingerprint_id"], item["keep"]["recorded_raw_sha256"], "recorded_keep")]
    if chain and current_keep_id:
        keep_targets.append((current_keep_id, keep_check["fingerprint_id"], keep_sha, "current_keep"))
    commit_row = state.commit_evidence.get(op_id)
    if commit_row is not None:
        candidates.append(summary_from_evidence_row(commit_row))
    cache_versions = set()
    for keep_id, keep_fp_id, keep_raw, target in keep_targets:
        if not keep_id:
            continue
        rows = pair_reviews if target == "recorded_keep" else reviews.get(frozenset((op["file_id"], keep_id)), [])
        cache_rows = _pair_cache_rows(conn, op["expected_fingerprint_id"], keep_fp_id, before=op["created_at"])
        cache_versions |= {(r["auditor_version"], r["configuration_hash"]) for r in cache_rows}
        candidates += pair_candidates(
            rows, cache_rows, discard_file_id=op["file_id"], discard_fp_id=op["expected_fingerprint_id"],
            discard_raw=discard_raw, keep_file_id=keep_id, keep_fp_id=keep_fp_id, keep_raw=keep_raw,
            target=target,
        )
    recorded = [c for c in candidates if c.get("against") == "recorded_keep"]
    item["recorded_keep_evidence"] = max(recorded, key=_evidence_rank, default=None)
    evidence = max(candidates, key=_evidence_rank, default=None)
    if evidence is not None:
        evidence["pair_cache_versions"] = [list(v) for v in sorted(cache_versions)]
        evidence["candidate_count"] = len(candidates)
    item["evidence"] = evidence

    # Relations and protection.
    related = []
    pair_ids = {op["file_id"], op["keep_file_id"], current_keep_id} - {None}
    for decision in decisions:
        ends = {decision["left_file_id"], decision["right_file_id"]}
        if op["file_id"] in ends:
            related.append({
                **{k: decision[k] for k in ("decision_id", "left_file_id", "right_file_id", "verdict")},
                "human": quarantine_pipeline.is_human_decision(decision, state.cutoff),
            })
    item["decisions"] = related
    # Post-patch human decisions take precedence (block); pre-patch ones and
    # pipeline batch approvals are evidence the AI re-judges (decision 6).
    # same_content on this very pair agrees with the quarantine and is no
    # obstacle; a different verdict on the pair conflicts; a relation to a
    # third file links the discard to something a person decided.
    def on_pair(d):
        return {d["left_file_id"], d["right_file_id"]} <= pair_ids

    def relation(d):
        if on_pair(d) and d["verdict"] == "same_content":
            return None
        return "conflict" if on_pair(d) else "linked"
    # A post-patch human same_content on this pair agrees with keeping one
    # copy, so it never blocks a purge -- but it does forbid any AI verdict
    # that would restore or swap the copies (enforced in assess and plan).
    item["human_same_content"] = any(
        d["human"] and d["verdict"] == "same_content" and on_pair(d) for d in related)
    human = {relation(d) for d in related if d["human"]} - {None}
    legacy = {relation(d) for d in related if not d["human"]} - {None}
    if "conflict" in human:
        reasons.append("human_relation_conflict")
    elif "linked" in human:
        reasons.append("human_relation_linked")
    elif legacy:
        reasons.append("legacy_relation")
    if keep_check and discard_row and discard_row["variant_id"] and keep_check["variant_id"] \
            and discard_row["variant_id"] != keep_check["variant_id"]:
        reasons.append("variant_mismatch")

    current_shas = {op["file_id"]: discard_sha}
    if current_keep_id:
        current_shas[current_keep_id] = keep_sha
    prior_rows = pair_reviews if not chain else reviews.get(frozenset((op["file_id"], current_keep_id)), [])
    item["prior_assessments"] = _legacy_assessments(prior_rows, current_shas)
    item["same_keep_operation_ids"] = [
        other for other in by_keep.get(current_keep_id or op["keep_file_id"], []) if other != op_id
    ]

    # A recorded AI verdict is reused only while both raw SHAs, the current
    # keep and the policy major version are unchanged.
    reused = None
    latest = (state.assessments.get(op_id) or [None])[-1]
    if latest is not None:
        if (latest["left_file_id"] == op["file_id"]
                and latest["right_file_id"] == current_keep_id
                and latest["left_raw_sha256"] == discard_sha
                and latest["right_raw_sha256"] == keep_sha
                and policy_major(latest["policy_version"]) == policy_major(POLICY_VERSION)):
            reused = latest
        else:
            reasons.append("assessment_stale")
    item["assessment"] = None if reused is None else {
        k: reused[k] for k in ("assessment_id", "batch_id", "verdict", "preferred_file_id",
                               "reason", "evidence_sha256", "policy_version", "created_at")
    }

    # Holds recorded by an earlier AI pass or a hold folder are never cleared
    # automatically, even if the machine evidence alone would allow it.
    if item["state_hint"] == "hold_merge":
        reasons.append("hold_merge")
    if any(a["sha_match"] and a["disposition"] in HOLD_DISPOSITIONS for a in item["prior_assessments"]):
        reasons.append("prior_ai_hold")

    # Classification before any AI read.
    if op["action"] == "exact_quarantine":
        if not op["keep_file_id"] or lineage_error:
            pass
        elif discard_sha and keep_sha and discard_sha == keep_sha:
            reasons = [r for r in reasons if r not in ("lineage_depth", "keep_changed_since_quarantine")]
        else:
            reasons.append("exact_bytes_no_longer_match_keep")
    else:
        evidence_reasons = _evidence_reasons(evidence)
        if (compute_copy_selection and disposition is None and not chain and keep_check
                and evidence_reasons and set(evidence_reasons) <= RECOMPUTABLE_REASONS
                and not any(r in BLOCKING_REASONS for r in reasons)
                and all(str(p).lower().endswith(".txt") for p in (discard.get("path"), keep_check.get("path")))):
            computed = _compute_copy_evidence(discard, keep_check)
            if computed is not None:
                computed["replaced_evidence"] = {
                    k: evidence.get(k) for k in ("source", "review_id", "classification")
                } if evidence else None
                evidence = item["evidence"] = computed
                evidence_reasons = _evidence_reasons(evidence)
        reasons.extend(evidence_reasons)
    reasons = sorted(set(reasons))
    if disposition is not None:
        category = disposition
    elif any(r in BLOCKING_REASONS for r in reasons):
        category = "blocked"
    elif reused is not None:
        # Same bytes, same keep, same policy: the AI does not read it again.
        category = "assessed"
    elif (item["state_hint"] == "cleared"
          and str(item.get("state_reason") or "").endswith(HUMAN_DECISION_REASON)):
        # A post-patch human discard: never sent to the AI.
        category = "human_decided"
    elif (item["state_hint"] == "cleared"
          and str(item.get("state_reason") or "").endswith(APPROVED_FOLDER_REASON)):
        # Decision 5 (revised 2026-12-04): a pre-patch user-approved folder
        # discard is read by the stage-2 AI; until its verdict is recorded
        # the cleanup plan does not purge it (``awaiting_ai``).
        category = "needs_ai"
        reasons = sorted(set(reasons) | {"approved_folder_backfill"})
    elif (item["state_hint"] == "cleared" and not item.get("lineage_depth")
          and str(item.get("state_reason") or "").startswith(APPROVED_REASON_PREFIXES)):
        # Quarantined by an approved stage-3 plan or merge: the verdict (or
        # the merge's containment proof) was the read; no second AI pass.
        category = "approved_cleared"
    elif reasons:
        category = "needs_ai"
    else:
        category = "auto_clear"
    item["category"] = category
    item["reasons"] = reasons
    # Conditions that do not need an AI read but must be cleared before a
    # managed mutation path will accept the file. An active keep must be
    # rebound first; an inactive quarantine's device-only drift is accepted
    # by the managed purge/restore custody check itself.
    item["execution_notes"] = sorted(
        "keep_device_drift" for check in (keep_check or {},) if check.get("device_drift")
    )
    item["reusable_prior_assessment"] = any(a["sha_match"] for a in item["prior_assessments"])
    item["inventory"] = {
        "operation_id": op_id,
        "discard_file_id": op["file_id"],
        "discard_raw_sha256": discard_sha,
        "current_keep_file_id": current_keep_id,
        "current_keep_raw_sha256": keep_sha,
    }
    return item


# ------------------------------------------------------------------ queue

def queue_report(db_path, *, hash_files=True, compute_copy_selection=False):
    conn = open_readonly(db_path)
    try:
        identity = _db_identity(conn, db_path)
        _, items = build_items(
            conn, hash_files=hash_files, compute_copy_selection=compute_copy_selection,
        )
    finally:
        conn.close()
    inventory = [item["inventory"] for item in sorted(items, key=lambda i: i["operation_id"])]
    counts = {}
    reason_counts = {}
    for item in items:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
        for reason in item["reasons"]:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
    return {
        "kind": "quarantine_review_queue",
        "tool_version": TOOL_VERSION,
        "policy_version": POLICY_VERSION,
        "read_only": True,
        "hashed_files": hash_files,
        "computed_copy_selection": compute_copy_selection and hash_files,
        "db": identity,
        "target_count": len(items),
        "counts": dict(sorted(counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "inventory_sha256": _canonical_sha(inventory),
        "inventory": inventory,
        "items": [
            {k: v for k, v in item.items() if k not in _INTERNAL_ITEM_KEYS}
            for item in sorted(items, key=lambda i: (i["category"], i["operation_id"]))
        ],
    }


# ----------------------------------------------------------------- packet

def _read_text(path, encoding, max_bytes):
    raw = _read_raw(path, max_bytes)
    encodings = [encoding] if encoding else []
    # A byte order mark names its encoding (UTF-16 text is otherwise unreadable here).
    for bom, name in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if raw.startswith(bom) and name not in encodings:
            encodings.append(name)
    encodings += [e for e in ("utf-8", "cp949") if e not in encodings]
    for name in encodings:
        try:
            return raw, name, io.TextIOWrapper(io.BytesIO(raw), encoding=name, errors="strict", newline=None).read()
        except (UnicodeDecodeError, LookupError):
            continue
    raise QuarantineReviewError(f"strict text decoding failed: {path}")


def _read_raw(path, max_bytes):
    """The file's bytes, read no-follow and identity-stable."""
    with opened_regular_file_nofollow(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)) as fd:
        info = os.fstat(fd)
        if info.st_size > max_bytes:
            raise QuarantineReviewError(f"file exceeds packet byte limit: {path}")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(fd)
    if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
    ):
        raise QuarantineReviewError(f"file changed during read: {path}")
    return b"".join(chunks)


class _TextMap:
    """Map normalized (NFC, whitespace-free) offsets back to physical lines.

    Tokens are built exactly like ``read_normalized_line_sequence``: one per
    non-empty physical line, so copy-selection gap coordinates (which fall on
    token boundaries) resolve to 1-based raw line numbers.
    """

    def __init__(self, text):
        self.lines = text.splitlines()
        if self.lines:
            self.lines[0] = self.lines[0].lstrip("﻿")
        self.tokens, self.token_lines, self.starts = [], [], []
        offset = 0
        for number, line in enumerate(self.lines):
            token = strip_whitespace(unicodedata.normalize("NFC", line))
            if not token:
                continue
            self.tokens.append(token)
            self.token_lines.append(number)
            self.starts.append(offset)
            offset += len(token)
        self.total = offset

    def token_index(self, offset):
        return max(0, bisect.bisect_right(self.starts, offset) - 1)

    def line_range(self, lo, hi):
        if not self.tokens:
            return 0, 0
        first = self.token_index(lo)
        last = self.token_index(max(lo, hi - 1))
        return self.token_lines[first], self.token_lines[last]

    def tokens_between(self, lo, hi):
        first = bisect.bisect_left(self.starts, lo)
        last = bisect.bisect_left(self.starts, hi)
        return self.tokens[first:last]

    def chapter_before(self, line_number):
        from copy_selection import _is_chapter
        for number in range(min(line_number, len(self.lines) - 1), -1, -1):
            token = strip_whitespace(unicodedata.normalize("NFC", self.lines[number]))
            if token and _is_chapter(token):
                return {"line": number + 1, "text": self.lines[number].strip()[:120]}
        return None

    def excerpt(self, first, last, *, context, max_chars):
        start, end = max(0, first - context), min(len(self.lines) - 1, last + context)
        body = "\n".join(self.lines[start:end + 1])
        truncated = len(body) > max_chars
        if truncated:
            half = max_chars // 2
            body = body[:half] + "\n…[생략]…\n" + body[-half:]
        return {"raw_lines": [start + 1, end + 1], "text": body, "truncated": truncated}


def _gap_excerpts(gaps, maps, *, context, max_chars, total_chars):
    from copy_selection import _content
    excerpts = []
    used = 0
    for gap in gaps:
        role = gap.get("role")
        text_map = maps.get(role)
        rng = gap.get("normalized_range")
        if text_map is None or not isinstance(rng, list) or len(rng) != 2:
            continue
        if used >= total_chars:
            excerpts.append({"gap": gap, "skipped": "packet character budget"})
            continue
        lo, hi = rng
        first, last = text_map.line_range(lo, hi)
        entry = {
            "role": role, "kind": gap.get("kind"), "normalized_range": rng,
            "content_chars": gap.get("content_chars"),
            "chapter_before": text_map.chapter_before(first),
            **text_map.excerpt(first, last, context=context, max_chars=min(max_chars, total_chars - used)),
        }
        if gap.get("content_sha256"):
            recomputed = hashlib.sha256(_content(text_map.tokens_between(lo, hi)).encode()).hexdigest()
            entry["content_sha256_verified"] = recomputed == gap["content_sha256"]
        other = maps.get("keep" if role == "discard" else "discard")
        counter = gap.get("counterpart_range")
        if other is not None and isinstance(counter, list) and len(counter) == 2:
            c_first, c_last = other.line_range(*counter)
            entry["counterpart"] = {
                "normalized_range": counter,
                **other.excerpt(c_first, c_last, context=context, max_chars=min(max_chars // 2, 600)),
            }
        used += len(entry["text"]) + len((entry.get("counterpart") or {}).get("text", ""))
        excerpts.append(entry)
    return excerpts


def _edge_excerpts(text_map, chars):
    head, tail = [], []
    count = 0
    for line in text_map.lines:
        head.append(line)
        count += len(line)
        if count >= chars:
            break
    count = 0
    for line in reversed(text_map.lines):
        tail.append(line)
        count += len(line)
        if count >= chars:
            break
    return {"head": "\n".join(head)[:chars * 2], "tail": "\n".join(reversed(tail))[-chars * 2:]}


def packet(db_path, operation_id, *, compute_copy_selection=False, context_lines=3,
           max_excerpt_chars=2_000, max_total_chars=40_000, edge_chars=600,
           max_file_bytes=64 * 1024 * 1024):
    conn = open_readonly(db_path)
    try:
        identity = _db_identity(conn, db_path)
        _, items = build_items(conn, operation_ids=[int(operation_id)])
    finally:
        conn.close()
    item = items[0]
    result = {
        "kind": "quarantine_review_packet",
        "tool_version": TOOL_VERSION,
        "policy_version": POLICY_VERSION,
        "read_only": True,
        "db": identity,
        "item": {k: v for k, v in item.items() if k not in _INTERNAL_ITEM_KEYS},
        "inventory": item["inventory"],
        "reading": {},
        "followup": (
            "더 읽어야 하면 ai_review_tools.py --left <discard> --right <keep>로 범위를 넓힌다. "
            "이 packet은 판정이나 삭제 승인이 아니다."
        ),
    }
    discard, keep = item.get("discard") or {}, item.get("current_keep")
    if item["category"] == "blocked" or not keep or item["disposition"]:
        result["reading"]["skipped"] = "blocked, disposed or no active keep"
        return result
    paths = {"discard": discard.get("path"), "keep": keep.get("path")}
    if not all(p and p.lower().endswith(".txt") for p in paths.values()):
        result["reading"]["skipped"] = "excerpts support TXT pairs only; use ai_review_tools.py"
        return result
    maps = {}
    for role, check in (("discard", discard), ("keep", keep)):
        raw, encoding, text = _read_text(paths[role], check.get("encoding"), max_file_bytes)
        expected = check.get("current_sha256") or check.get("fingerprint_raw_sha256")
        if expected and hashlib.sha256(raw).hexdigest() != expected:
            raise QuarantineReviewError(f"{role} bytes changed after queue check")
        maps[role] = _TextMap(text)
        result["reading"][role] = {
            "path": paths[role], "encoding": encoding, "raw_lines": len(maps[role].lines),
            "normalized_chars": maps[role].total, "edges": _edge_excerpts(maps[role], edge_chars),
        }
    evidence = item.get("evidence") or {}
    # Coordinates apply only to the exact bytes checked and read above.
    checked_shas = {"discard": discard.get("current_sha256"), "keep": keep.get("current_sha256")}
    gaps_match_pair = all(checked_shas.values()) and evidence.get("bound_raw_sha256") == checked_shas
    gaps = (evidence.get("gaps") or []) if gaps_match_pair else []
    gap_source = "recorded" if gaps else None
    if not gaps_match_pair and evidence.get("gaps"):
        result["reading"]["recorded_gaps_skipped"] = "not bound to the checked discard and keep bytes"
    if not gaps and compute_copy_selection:
        computed = _compute_copy_evidence(discard, keep)
        if computed is None:
            raise QuarantineReviewError("copy selection could not be computed on the checked bytes")
        result["computed_evidence"] = computed
        gaps = computed["gaps"]
        gap_source = "computed"
    result["reading"]["gap_source"] = gap_source
    result["reading"]["gap_excerpts"] = _gap_excerpts(
        gaps, maps, context=context_lines, max_chars=max_excerpt_chars, total_chars=max_total_chars,
    )
    result["reading"]["excerpt_chars"] = sum(
        len(e.get("text", "")) + len((e.get("counterpart") or {}).get("text", ""))
        for e in result["reading"]["gap_excerpts"]
    )
    return result


# -------------------------------------------------------------------- CLI

def _write_output(payload, output):
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if not output:
        sys.stdout.write(text)
        return
    from mutation_io import write_private_new

    write_private_new(text, output)


def main(argv=None):
    from project_paths import CONTENT_MAP_DB, FILE_INDEX, HOUSE_DIR, STATE_DB, TEMP_DIR

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(STATE_DB), help="state DB (a backup-API snapshot is preferred)")
    sub = parser.add_subparsers(dest="command", required=True)
    queue_parser = sub.add_parser("queue", help="classify undisposed quarantine operations (read-only)")
    queue_parser.add_argument("--no-hash", action="store_true", help="skip content hashing; stat identity only")
    queue_parser.add_argument("--compute", action="store_true",
                              help="replace missing/one-way legacy TXT evidence with in-memory copy selection")
    queue_parser.add_argument("--summary", action="store_true", help="omit per-item detail")
    queue_parser.add_argument("--output", help="new file to write (never overwritten)")
    packet_parser = sub.add_parser("packet", help="bounded AI packet for one operation (read-only)")
    packet_parser.add_argument("--op", type=int, required=True)
    packet_parser.add_argument("--compute", action="store_true",
                               help="run copy selection in memory when no gaps were recorded")
    packet_parser.add_argument("--context-lines", type=int, default=3)
    packet_parser.add_argument("--max-excerpt-chars", type=int, default=2_000)
    packet_parser.add_argument("--output", help="new file to write (never overwritten)")
    sweep_parser = sub.add_parser("sweep", help="stage 3 candidate inventory over the whole house (read-only)")
    sweep_parser.add_argument("--cache", default=str(CONTENT_MAP_DB), help="content map cache")
    sweep_parser.add_argument("--max-title-group", type=int, default=64)
    sweep_parser.add_argument("--no-hash", action="store_true", help="do not hash quarantined files")
    sweep_parser.add_argument("--summary", action="store_true", help="omit per-pair detail")
    sweep_parser.add_argument("--house", default=str(HOUSE_DIR), help="house root (volume cases)")
    sweep_parser.add_argument("--recall", action="store_true",
                              help="stage-2 incremental recall: only files ingested after the watermark")
    sweep_parser.add_argument("--output", help="new file to write (never overwritten)")
    sweep_hold = sub.add_parser("sweep-hold", help="open a review relation for each actionable sweep pair "
                                "(DB only; stage 2 judges them)")
    sweep_hold.add_argument("--report", required=True, help="sweep output (without --summary)")
    sweep_hold.add_argument("--house", default=str(HOUSE_DIR))
    sweep_hold.add_argument("--temp", default=str(TEMP_DIR))
    sweep_hold.add_argument("--dry-run", action="store_true", help="list what would open (read-only)")
    sweep_assess = sub.add_parser("sweep-assess", help="record a sweep batch of verdicts (DB only)")
    sweep_assess.add_argument("--cache", default=str(CONTENT_MAP_DB))
    sweep_assess.add_argument("--batch", required=True, help="sweep_assessments JSON file")
    sweep_assess.add_argument("--house", default=str(HOUSE_DIR))
    sweep_assess.add_argument("--temp", default=str(TEMP_DIR))
    sweep_plan = sub.add_parser("sweep-plan", help="execution list for a sweep batch (read-only)")
    sweep_plan.add_argument("--batch", required=True, help="sweep batch ID")
    sweep_plan.add_argument("--house", default=str(HOUSE_DIR))
    sweep_plan.add_argument("--temp", default=str(TEMP_DIR))
    sweep_plan.add_argument("--output", help="new file to write (never overwritten)")
    sweep_apply = sub.add_parser("sweep-apply", help="execute a confirmed sweep plan (managed paths)")
    sweep_apply.add_argument("--plan", required=True)
    sweep_apply.add_argument("--house", default=str(HOUSE_DIR))
    sweep_apply.add_argument("--temp", default=str(TEMP_DIR))
    sweep_apply.add_argument("--index", default=str(FILE_INDEX))
    sweep_apply.add_argument("--confirm-count", type=int, required=True)
    sweep_apply.add_argument("--confirm-plan-sha256", required=True)
    merge_suggest = sub.add_parser("merge-suggest", help="manifest of a donor's missing blocks from a line diff "
                                   "(read-only)")
    merge_suggest.add_argument("--base", required=True, help="base file ID (kept byte for byte)")
    merge_suggest.add_argument("--donor", required=True, help="donor file ID")
    merge_suggest.add_argument("--output", help="new file to write (never overwritten)")
    merge_build = sub.add_parser("merge-build", help="build and verify a source-span merge candidate")
    merge_build.add_argument("--manifest", required=True)
    merge_build.add_argument("--output-dir", required=True, help="existing private (0700) directory")
    merge_build.add_argument("--house", default=str(HOUSE_DIR))
    merge_plan = sub.add_parser("merge-plan", help="adoption list for a verified candidate (read-only)")
    merge_plan.add_argument("--build", required=True, help="merge build report")
    merge_plan.add_argument("--review", required=True, help="accepted merge_join_review JSON")
    merge_plan.add_argument("--temp", default=str(TEMP_DIR))
    merge_plan.add_argument("--house", default=str(HOUSE_DIR))
    merge_plan.add_argument("--output", help="new file to write (never overwritten)")
    merge_plan.add_argument("--supersedes", type=int, nargs="*", default=[],
                            help="active non-person decision IDs between the originals this merge overturns "
                                 "(as the approved review batch named them)")
    merge_apply = sub.add_parser("merge-apply", help="adopt a confirmed merge (managed intake + quarantine)")
    merge_apply.add_argument("--plan", required=True)
    merge_apply.add_argument("--build", required=True)
    merge_apply.add_argument("--review", required=True)
    merge_apply.add_argument("--house", default=str(HOUSE_DIR))
    merge_apply.add_argument("--temp", default=str(TEMP_DIR))
    merge_apply.add_argument("--index", default=str(FILE_INDEX))
    merge_apply.add_argument("--confirm-count", type=int, required=True)
    merge_apply.add_argument("--confirm-plan-sha256", required=True)
    merge_proof = sub.add_parser("merge-record-proof", help="keep the proof of a merge adopted before proofs "
                                 "were recorded (purge proves its originals again from it)")
    merge_proof.add_argument("--build", required=True, help="merge build report")
    merge_proof.add_argument("--review", required=True, help="the accepted merge_join_review it was adopted with")
    amend_plan = sub.add_parser("merge-amend-plan", help="re-prove a merge's quarantined originals; with "
                                "--request, add disposable spans to its proof (read-only)")
    amend_plan.add_argument("--candidate", required=True, help="candidate SHA-256 or its first 16+ hex")
    amend_plan.add_argument("--request", help="merge_proof_amendment_request JSON")
    amend_plan.add_argument("--output", help="new file to write (never overwritten)")
    amend_apply = sub.add_parser("merge-amend-apply", help="record an approved proof amendment (write once)")
    amend_apply.add_argument("--plan", required=True)
    amend_apply.add_argument("--request", required=True)
    amend_apply.add_argument("--confirm-count", type=int, required=True)
    amend_apply.add_argument("--confirm-plan-sha256", required=True)
    pair_parser = sub.add_parser("pair-packet", help="bounded AI packet for one file pair (read-only)")
    pair_parser.add_argument("--cache", default=str(CONTENT_MAP_DB))
    pair_parser.add_argument("--left", required=True)
    pair_parser.add_argument("--right", required=True)
    pair_parser.add_argument("--context-lines", type=int, default=3)
    pair_parser.add_argument("--max-excerpt-chars", type=int, default=2_000)
    pair_parser.add_argument("--output", help="new file to write (never overwritten)")
    for name, helptext in (
        ("assess", "record an AI verdict batch (DB only, one backup)"),
        ("plan", "read-only execution list for a batch"),
        ("apply", "execute a confirmed plan through managed paths"),
    ):
        command = sub.add_parser(name, help=helptext)
        command.add_argument("--house", default=str(HOUSE_DIR))
        command.add_argument("--temp", default=str(TEMP_DIR))
        if name == "assess":
            command.add_argument("--batch", required=True, help="quarantine_assessments JSON file")
            command.add_argument("--compute", action="store_true",
                                 help="same in-memory copy selection as queue --compute for auto-clear")
        elif name == "plan":
            command.add_argument("--batch", required=True, help="review batch ID")
            command.add_argument("--include-cleared", action="store_true",
                                 help="also purge items already cleared outside this batch")
            command.add_argument("--output", help="new file to write (never overwritten)")
        else:
            command.add_argument("--plan", required=True)
            command.add_argument("--index", default=str(FILE_INDEX))
            command.add_argument("--confirm-count", type=int, required=True)
            command.add_argument("--confirm-plan-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command in ("assess", "plan", "apply"):
            import quarantine_cleanup
            if args.command == "assess":
                payload = quarantine_cleanup.assess(
                    args.db, args.batch, house_dir=Path(args.house), temp_dir=Path(args.temp),
                    compute_copy_selection=args.compute)
            elif args.command == "plan":
                payload = quarantine_cleanup.build_plan(
                    args.db, args.batch, house_dir=Path(args.house), include_cleared=args.include_cleared)
            else:
                payload = quarantine_cleanup.apply(
                    args.db, args.plan, house_dir=Path(args.house), temp_dir=Path(args.temp),
                    index_path=Path(args.index), confirm_count=args.confirm_count,
                    confirm_plan_sha256=args.confirm_plan_sha256)
            _write_output(payload, getattr(args, "output", None))
            return 0 if payload.get("status", "succeeded") == "succeeded" else 1
        if args.command in ("merge-suggest", "merge-build", "merge-plan", "merge-apply", "merge-record-proof",
                            "merge-amend-plan", "merge-amend-apply"):
            import merge_candidates
            if args.command == "merge-amend-plan":
                payload = merge_candidates.amend_plan(args.db, args.candidate, args.request)
            elif args.command == "merge-amend-apply":
                payload = merge_candidates.amend_apply(args.db, args.plan, args.request,
                                                       confirm_count=args.confirm_count,
                                                       confirm_plan_sha256=args.confirm_plan_sha256)
            elif args.command == "merge-record-proof":
                payload = merge_candidates.record_adopted_proof(args.db, args.build, args.review)
            elif args.command == "merge-suggest":
                payload = merge_candidates.suggest(args.db, args.base, args.donor)
            elif args.command == "merge-build":
                payload = merge_candidates.build(args.db, args.manifest, args.output_dir,
                                                 house_dir=Path(args.house))
            elif args.command == "merge-plan":
                payload = merge_candidates.build_plan(args.db, args.build, args.review, temp_dir=Path(args.temp),
                                                      house_dir=Path(args.house), supersedes=args.supersedes)
            else:
                payload = merge_candidates.apply(
                    args.db, args.plan, args.build, args.review, house_dir=Path(args.house),
                    temp_dir=Path(args.temp), index_path=Path(args.index),
                    confirm_count=args.confirm_count, confirm_plan_sha256=args.confirm_plan_sha256)
            _write_output(payload, getattr(args, "output", None))
            return 0 if payload.get("status", "succeeded") == "succeeded" else 1
        if args.command in ("sweep-assess", "sweep-plan", "sweep-apply"):
            import stage3_cleanup
            if args.command == "sweep-assess":
                payload = stage3_cleanup.assess(args.db, args.cache, args.batch,
                                                house_dir=Path(args.house), temp_dir=Path(args.temp))
            elif args.command == "sweep-plan":
                payload = stage3_cleanup.build_plan(args.db, args.batch, house_dir=Path(args.house),
                                                    temp_dir=Path(args.temp))
            else:
                payload = stage3_cleanup.apply(
                    args.db, args.plan, house_dir=Path(args.house), temp_dir=Path(args.temp),
                    index_path=Path(args.index), confirm_count=args.confirm_count,
                    confirm_plan_sha256=args.confirm_plan_sha256)
            _write_output(payload, getattr(args, "output", None))
            return 0 if payload.get("status", "succeeded") == "succeeded" else 1
        if args.command == "sweep-hold":
            import stage3_hold
            payload = stage3_hold.hold(args.db, args.report, house_dir=Path(args.house),
                                       temp_dir=Path(args.temp), dry_run=args.dry_run)
            _write_output(payload, None)
            return 0
        if args.command in ("sweep", "pair-packet"):
            import stage3_sweep
            if args.command == "sweep":
                payload = stage3_sweep.sweep_report(
                    args.db, args.cache, max_title_group=args.max_title_group,
                    hash_quarantine=not args.no_hash, recall=args.recall, house_dir=Path(args.house))
                if args.summary:
                    payload.pop("pairs")
                    payload.pop("quarantine_ops")
            else:
                payload = stage3_sweep.pair_packet(
                    args.db, args.cache, args.left, args.right,
                    context_lines=args.context_lines, max_excerpt_chars=args.max_excerpt_chars)
            _write_output(payload, args.output)
            return 0
        if args.command == "queue":
            payload = queue_report(args.db, hash_files=not args.no_hash, compute_copy_selection=args.compute)
            if args.summary:
                payload.pop("items")
                payload.pop("inventory")
        else:
            payload = packet(
                args.db, args.op, compute_copy_selection=args.compute,
                context_lines=args.context_lines, max_excerpt_chars=args.max_excerpt_chars,
            )
    except QuarantineReviewError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    _write_output(payload, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
