"""Stage 3 periodic sweep: read-only candidate inventory over the whole house.

Candidates come from five sources (each pair keeps every source it came from):

* ``title``: active house files sharing a normalized core title
* ``content``: files whose content maps share sampled chunks (title independent)
* ``legacy_decision``: an active pre-cutoff decision between two active files
* ``legacy_review``: a review row carrying an old AI review opinion
* user-approved folder quarantines without an AI verdict (decision 5), listed
  as ``quarantine_ops`` through the stage 2 queue classification (stage 2
  judges them too; whichever verdict comes first is reused)

Pairs are classified from the content maps alone (no file reads). Automatic
disposal still needs the ordered-body proof that re-reads files at plan time;
``auto_one_copy`` only marks pairs the AI does not have to read.
See docs/design/stage3-sweep.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import unicodedata
from pathlib import Path

import content_map
import policy_manifest
import quarantine_pipeline
from quarantine_review import (
    QuarantineReviewError,
    _TextMap,
    _db_identity,
    _edge_excerpts,
    _json,
    _read_text,
    build_items,
    open_readonly,
)
from text_preview import ORDERED_BODY_MIN_SOURCE_CHARS
from volume_policy import coordinates_compatible

TOOL_VERSION = "stage3-sweep-1"
HIGH_COVERAGE_PPM = 950_000      # mirrors the ordered-body identity threshold
LOW_COVERAGE_PPM = 50_000        # below this both ways: no body relation
MAX_TITLE_GROUP = 64
SUPPORTED_EXTS = (".txt", ".epub")
SOURCES = ("title", "content", "legacy_decision", "legacy_review")

# Categories in the order they are decided.
CATEGORIES = (
    "blocked",          # a map is missing or a file left the active house
    "human_decided",    # a post-cutoff human decision covers the pair
    "assessed",         # a valid file_pair verdict for the same bytes and policy
    "no_relation",      # less than LOW coverage both ways
    "format_preserved", # TXT and EPUB copies are kept by policy
    "auto_one_copy",    # same body both ways, no guard: plan proves it on files
    "approved_pending", # a verdict on these bytes awaits execution (carried, no new read)
    "pending_followup", # merge / foreign / human verdict awaiting its own procedure
    "needs_ai",
)


def _title_key(core_title):
    value = unicodedata.normalize("NFC", str(core_title or "")).strip().casefold()
    return value or None


def _canonical_pair(a, b):
    return (a, b) if a < b else (b, a)


class _Library:
    """Active house files with what classification needs, read once."""

    def __init__(self, conn):
        self.files = {}
        rows = conn.execute(
            "SELECT x.*, f.raw_sha256 AS fp_raw_sha256, f.status AS fp_status, f.encoding AS fp_encoding, "
            "a.core_title AS analysis_core_title, v.work_bucket_id AS work_bucket_id "
            "FROM files x LEFT JOIN fingerprints f ON f.fingerprint_id = x.current_fingerprint_id "
            "LEFT JOIN file_analysis a ON a.file_id = x.file_id "
            "LEFT JOIN variants v ON v.variant_id = x.variant_id "
            "WHERE x.active = 1 AND x.source = 'house'"
        ).fetchall()
        for row in rows:
            ext = Path(row["canonical_path"]).suffix.casefold()
            if ext not in SUPPORTED_EXTS:
                continue
            self.files[row["file_id"]] = dict(row, ext=ext)
        self.representatives = {r[0] for r in conn.execute("SELECT file_id FROM representatives")}
        self.cutoff = quarantine_pipeline.pipeline_cutoff(conn)
        self.decisions = {}
        for row in conn.execute(
            "SELECT decision_id, left_file_id, right_file_id, verdict, evidence_json "
            "FROM decisions WHERE active = 1"
        ):
            if row["left_file_id"] in self.files and row["right_file_id"] in self.files:
                pair = _canonical_pair(row["left_file_id"], row["right_file_id"])
                self.decisions.setdefault(pair, []).append(dict(row))
        # Automatic pairs whose ordered-body proof failed at a plan: the same
        # bytes go to the AI instead of looping through auto_one_copy.
        self.auto_proof_failed = set()
        for (result,) in conn.execute(
            "SELECT result_json FROM review_batches WHERE kind = 'periodic_sweep' AND result_json IS NOT NULL"
        ):
            for entry in (_json(result).get("auto_proof_failed") or ()):
                if isinstance(entry, list) and len(entry) == 4:
                    self.auto_proof_failed.add(tuple(entry))
        self.assessments = {}
        for row in conn.execute(
            "SELECT * FROM ai_assessments WHERE subject_kind = 'file_pair' AND legacy_route IS NULL "
            "ORDER BY assessment_id"
        ):
            pair = _canonical_pair(row["left_file_id"], row["right_file_id"])
            self.assessments[pair] = dict(row)   # the most recent one wins

        # Title keys a person or a strong match tied to a work.
        self.work_aliases = {}
        for row in conn.execute("SELECT alias_key, work_bucket_id FROM work_aliases"):
            key = _title_key(row["alias_key"])
            if key:
                self.work_aliases.setdefault(key, set()).add(row["work_bucket_id"])
        self.unmappable = set()

    def raw_sha(self, file_id):
        return self.files[file_id]["fp_raw_sha256"]

    def attach_cache(self, cache_conn):
        """Resolve files without a fingerprint through the cache's identity memo,
        and note which files the backfill could not map (recorded failure)."""
        failures = {r[0] for r in cache_conn.execute(
            "SELECT raw_sha256 FROM failures WHERE map_version = ?", (content_map.MAP_VERSION,))}
        for row in self.files.values():
            identity = None
            if not row["fp_raw_sha256"]:
                try:
                    st = os.stat(row["canonical_path"], follow_symlinks=False)
                    identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                except OSError:
                    identity = None
                if identity is not None:
                    known = cache_conn.execute(
                        "SELECT raw_sha256 FROM file_identities WHERE dev = ? AND ino = ? AND size = ? "
                        "AND mtime_ns = ?", identity).fetchone()
                    if known:
                        row["fp_raw_sha256"] = known[0]
            key = row["fp_raw_sha256"] or (content_map.identity_key(identity) if identity else None)
            if key and key in failures:
                self.unmappable.add(row["file_id"])


MAX_GROUP_PAIRS = 5_000


def _title_pairs(library, max_group, only_files=None):
    """Pairs that share a title key, a managed work, or a work alias.

    A large group (a long series) pairs only files whose coordinates are
    compatible (the same volume or an overlapping range): different volumes
    are not duplicates. Only a group still too large after that is overflow.
    """
    groups = {}
    for file_id, row in library.files.items():
        key = _title_key(row["analysis_core_title"])
        labels = set()
        if key:
            labels.add(("title", key))
            labels.update(("work", work) for work in library.work_aliases.get(key, ()))
        if row.get("work_bucket_id") is not None:
            labels.add(("work", row["work_bucket_id"]))
        for label in labels:
            groups.setdefault(label, []).append(file_id)
    pairs, overflow = set(), 0
    for members in groups.values():
        if len(members) < 2:
            continue
        members = sorted(set(members))
        if only_files is not None and not only_files & set(members):
            continue
        found = set()
        for i, left in enumerate(members):
            for right in members[i + 1:]:
                if len(members) <= max_group or coordinates_compatible(library.files[left], library.files[right]):
                    found.add((left, right))
        if len(found) > MAX_GROUP_PAIRS:
            overflow += 1
            continue
        pairs |= found
    return pairs, overflow


def _content_pairs(library, cache_conn, only_files=None):
    by_sha = {}
    for file_id, row in library.files.items():
        if row["fp_raw_sha256"]:
            by_sha.setdefault(row["fp_raw_sha256"], []).append(file_id)
    # Document frequency counts the active library only (decision: a cache
    # that keeps retired copies must not hide current pairs).
    map_sha = {r[0]: r[1] for r in cache_conn.execute(
        "SELECT map_id, raw_sha256 FROM maps WHERE map_version = ?", (content_map.MAP_VERSION,))
        if r[1] in by_sha}
    delta = None
    if only_files is not None:
        wanted = {library.files[f]["fp_raw_sha256"] for f in only_files if library.files[f]["fp_raw_sha256"]}
        delta = {map_id for map_id, sha in map_sha.items() if sha in wanted}
    found, stats = content_map.recall_pairs(cache_conn, active_map_ids=set(map_sha), delta_map_ids=delta)
    # Same normalized body, whatever its length or format.
    equal = content_map.normalized_equal_pairs(cache_conn, map_sha)
    if delta is not None:
        equal = {pair for pair in equal if pair[0] in delta or pair[1] in delta}
    stats["normalized_equal_pairs"] = len(equal)
    pairs = set()
    for (left_map, right_map), _count in list(found) + [(pair, None) for pair in equal]:
        for left in by_sha.get(map_sha.get(left_map), ()):
            for right in by_sha.get(map_sha.get(right_map), ()):
                if left != right:
                    pairs.add(_canonical_pair(left, right))
    # Byte-identical active copies share one map; they are still a pair.
    for members in by_sha.values():
        members = sorted(members)
        for i, left in enumerate(members):
            for right in members[i + 1:]:
                pairs.add((left, right))
    if only_files is not None:
        pairs = {pair for pair in pairs if pair[0] in only_files or pair[1] in only_files}
    return pairs, stats


# Every committed way a file enters the house; recall covers them all.
HOUSE_ENTRY_ACTIONS = ("house_ingest", "user_queue_accept", "user_queue_restore", "queue_restore",
                       "user_quarantine_restore")


def _ingest_marks(conn):
    """Latest committed house entry operation per file, and the overall latest."""
    rows = conn.execute(
        f"SELECT file_id, MAX(operation_id) FROM operations WHERE action IN "
        f"({','.join('?' * len(HOUSE_ENTRY_ACTIONS))}) AND state = 'committed' GROUP BY file_id",
        HOUSE_ENTRY_ACTIONS).fetchall()
    latest = max((row[1] for row in rows), default=0)
    return {row[0]: row[1] for row in rows}, latest


def _watermarks(conn):
    return {row["scope"]: dict(row) for row in conn.execute("SELECT * FROM recall_watermarks")}


def _legacy_review_pairs(conn, library):
    pairs = set()
    for row in conn.execute(
        "SELECT candidate_file_id, reference_file_id, evidence_json FROM review_items "
        "WHERE evidence_json LIKE '%ai_review_assessment%'"
    ):
        left, right = row["candidate_file_id"], row["reference_file_id"]
        if left in library.files and right in library.files and left != right:
            if _json(row["evidence_json"]).get("ai_review_assessment"):
                pairs.add(_canonical_pair(left, right))
    return pairs


class _MapCache:
    def __init__(self, cache_conn):
        self.conn = cache_conn
        self.loaded = {}

    def get(self, raw_sha):
        if not raw_sha:
            return None
        if raw_sha not in self.loaded:
            if len(self.loaded) > 4096:
                self.loaded.clear()
            self.loaded[raw_sha] = content_map.load_map(self.conn, raw_sha)
        return self.loaded[raw_sha]


def _guards(library, left, right):
    """Reasons that keep an otherwise identical pair away from automatic handling."""
    a, b = library.files[left], library.files[right]
    reasons = []
    if a["protected"] or b["protected"]:
        reasons.append("protected")
    if left in library.representatives or right in library.representatives:
        reasons.append("representative")
    if a["variant_id"] is not None or b["variant_id"] is not None:
        if a["variant_id"] != b["variant_id"]:
            reasons.append("variant_mismatch")
        else:
            reasons.append("managed_variant")
    if not coordinates_compatible(a, b):
        reasons.append("coordinate_conflict")
    if library.decisions.get((left, right)):
        reasons.append("legacy_relation")
    return reasons


def classify_pair(library, maps, left, right, sources):
    judgment_major = policy_manifest.judgment_major(policy_manifest.SWEEP_JUDGMENT_VERSION)
    a, b = library.files[left], library.files[right]
    entry = {
        "left_file_id": left, "right_file_id": right,
        "left_raw_sha256": a["fp_raw_sha256"], "right_raw_sha256": b["fp_raw_sha256"],
        "sources": sorted(sources), "reasons": [],
    }
    decisions = library.decisions.get((left, right), [])
    human = [d for d in decisions if quarantine_pipeline.is_human_decision(d, library.cutoff)]
    if human:
        entry.update(category="human_decided", decision_ids=[d["decision_id"] for d in human])
        return entry
    prior = library.assessments.get((left, right))
    if prior and (
        {prior["left_file_id"]: prior["left_raw_sha256"], prior["right_file_id"]: prior["right_raw_sha256"]}
        == {left: a["fp_raw_sha256"], right: b["fp_raw_sha256"]}
        and policy_manifest.judgment_major(prior["policy_version"]) == judgment_major
    ):
        # A verdict on these bytes exists. Both files are still active, so a
        # disposal or relation it called for has not happened yet: carry it
        # into the next plan instead of hiding the pair (no new AI read).
        entry.update(assessment_id=prior["assessment_id"], verdict=prior["verdict"])
        verdict = prior["verdict"]
        if verdict in ("both_preserve_variant", "distinct_work") and any(
                d["verdict"] == {"both_preserve_variant": "same_work_distinct_variant"}.get(verdict, verdict)
                for d in decisions):
            entry["category"] = "assessed"
        elif verdict in ("one_copy_ok", "both_preserve_variant", "distinct_work"):
            entry["category"] = "approved_pending"
        else:
            # merge_needed / foreign_insert / human_needed / technical_unresolved:
            # decided, waiting on its own procedure.
            entry["category"] = "pending_followup"
        return entry
    left_map, right_map = maps.get(a["fp_raw_sha256"]), maps.get(b["fp_raw_sha256"])
    if left_map is None or right_map is None:
        missing = [(side, fid) for side, fid, m in (("left", left, left_map), ("right", right, right_map))
                   if m is None]
        if all(fid in library.unmappable for _side, fid in missing):
            # The backfill tried and could not map it (damaged text, broken
            # EPUB): the AI reads the pair; it is not unfinished work.
            reasons = {f"unmappable:{side}" for side, _fid in missing}
            if {"legacy_decision", "legacy_review"} & set(sources):
                reasons.add("legacy_rejudge")
            entry["reasons"] = sorted(reasons)
            entry["category"] = "needs_ai"
        else:
            entry["reasons"] = [f"map_missing:{side}" for side, _fid in missing]
            entry["category"] = "blocked"
        return entry
    comparison = content_map.compare_pair(left_map, right_map)
    forward, reverse = comparison["forward"], comparison["reverse"]
    entry["maps"] = {
        "normalized_equal": comparison["normalized_equal"],
        "forward_ppm": forward["coverage_ppm"], "reverse_ppm": reverse["coverage_ppm"],
        "left_chars": forward["source_chars"], "right_chars": reverse["source_chars"],
        "left_gap_chars": forward["gap_chars"], "right_gap_chars": reverse["gap_chars"],
        "left_inner_gap_chars": forward["inner_gap_chars"],
        "right_inner_gap_chars": reverse["inner_gap_chars"],
        "complementary": comparison["complementary"],
    }
    if prior:
        entry["reasons"].append("assessment_stale")
    if forward["coverage_ppm"] < LOW_COVERAGE_PPM and reverse["coverage_ppm"] < LOW_COVERAGE_PPM:
        entry["category"] = "no_relation"
        return entry
    if a["ext"] != b["ext"]:
        entry["category"] = "format_preserved"
        return entry
    guards = _guards(library, left, right)
    same_body = comparison["normalized_equal"] or (
        forward["coverage_ppm"] >= HIGH_COVERAGE_PPM and reverse["coverage_ppm"] >= HIGH_COVERAGE_PPM)
    # Automatic handling re-proves the pair at plan time: identical normalized
    # text at any length, otherwise the TXT ordered-body rule, which needs a
    # long enough body. An EPUB pair (reading assets, spine) is read by the AI.
    provable = comparison["normalized_equal"] or (
        min(forward["source_chars"], reverse["source_chars"]) >= ORDERED_BODY_MIN_SOURCE_CHARS)
    proof_failed = (left, right, a["fp_raw_sha256"], b["fp_raw_sha256"]) in library.auto_proof_failed
    # Automatic disposal only where nothing calls for a reading: the pair was
    # found by its title (not only by shared text, which may be a misnamed
    # book), carries no earlier AI or human opinion, neither file awaits a
    # decision, and neither side has a substantial passage the other lacks.
    unique_side = forward["gap_chars"] >= 2000 or reverse["gap_chars"] >= 2000
    # A damaged text (lossless map: undecodable bytes) is not proof of the
    # same body; which copy keeps the readable characters is the AI's call.
    damaged = a["fp_raw_sha256"] != b["fp_raw_sha256"] and any(
        str(m.get("encoding") or "").startswith("lossless:") for m in (left_map, right_map))
    needs_reading = (
        damaged
        or "title" not in sources
        or {"legacy_decision", "legacy_review"} & set(sources)
        or {a["assignment_state"], b["assignment_state"]} & {"legacy_unresolved", "decision_required"}
        or unique_side
    )
    if (same_body and provable and not proof_failed and not guards and not needs_reading
            and not comparison["complementary"] and a["ext"] == ".txt"):
        entry["category"] = "auto_one_copy"
        return entry
    reasons = list(guards)
    if unique_side and not comparison["complementary"]:
        reasons.append("unique_passage")
    if damaged:
        reasons.append("damaged_text")
    if {a["assignment_state"], b["assignment_state"]} & {"legacy_unresolved", "decision_required"}:
        reasons.append("awaiting_decision")
    if same_body and not provable:
        reasons.append("short_body")
    if proof_failed:
        reasons.append("auto_proof_failed")
    if a["ext"] == ".epub":
        reasons.append("epub")
    if comparison["complementary"]:
        reasons.append("complementary")
    elif same_body:
        reasons.append("same_body")
    elif HIGH_COVERAGE_PPM <= max(forward["coverage_ppm"], reverse["coverage_ppm"]):
        reasons.append("containment")
    else:
        reasons.append("partial_overlap")
    if "legacy_decision" in sources or "legacy_review" in sources:
        reasons.append("legacy_rejudge")
    if "content" in sources and "title" not in sources:
        reasons.append("title_independent")
    entry["reasons"] = sorted(set(entry["reasons"] + reasons))
    entry["category"] = "needs_ai"
    return entry


def _components(pairs):
    parent = {}

    def find(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for entry in pairs:
        left, right = find(entry["left_file_id"]), find(entry["right_file_id"])
        if left != right:
            parent[max(left, right)] = min(left, right)
    for entry in pairs:
        entry["component"] = find(entry["left_file_id"])
    return len({entry["component"] for entry in pairs})


def sweep_report(db_path, cache_path, *, max_title_group=MAX_TITLE_GROUP, hash_quarantine=True, recall=False,
                 house_dir=None):
    """Stage 3 inventory, or with ``recall`` the stage-2 incremental recall.

    Recall looks only at pairs touching files ingested after the watermark
    (a full sweep under the current detection policy must exist) and leaves
    out pairs the stage-1 auditor already made a candidate of.
    """
    conn = open_readonly(db_path)
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] < 20:
            raise QuarantineReviewError("the sweep needs a schema 20 state DB")
        identity = _db_identity(conn, db_path)
        library = _Library(conn)
        detection_id = policy_manifest.detection_policy_id()
        ingest_of, covered = _ingest_marks(conn)
        watermarks = _watermarks(conn)
        since, new_files = None, None
        if recall:
            full = watermarks.get("full_sweep")
            if not full or full["detection_policy_version"] != detection_id:
                raise QuarantineReviewError(
                    "incremental recall needs a full sweep under the current detection policy")
            since = full["covered_ingest_operation_id"] or 0
            incremental = watermarks.get("incremental_recall")
            if incremental and incremental["detection_policy_version"] == detection_id:
                since = max(since, incremental["covered_ingest_operation_id"] or 0)
            new_files = {file_id for file_id, op in ingest_of.items() if op > since and file_id in library.files}
        cache = content_map.connect_cache(cache_path, create=False)
        try:
            library.attach_cache(cache)
            maps = _MapCache(cache)
            sources = {}
            title, title_overflow = _title_pairs(library, max_title_group, only_files=new_files)
            content, recall_stats = _content_pairs(library, cache, only_files=new_files)
            if recall:
                # A stage-1 review row is not a resolution: recall reads those
                # pairs too, so nothing waits on a person by default.
                title = {pair for pair in title if pair[0] in new_files or pair[1] in new_files}
                found_sets = (("title", title), ("content", content))
            else:
                # Pre-cutoff relations are judged again (decision 6); post-cutoff
                # human ones are kept and classify_pair reports them as such.
                legacy_decisions = {
                    pair for pair, rows in library.decisions.items()
                    if any(not quarantine_pipeline.is_human_decision(r, library.cutoff) for r in rows)}
                legacy_reviews = _legacy_review_pairs(conn, library)
                found_sets = (("title", title), ("content", content),
                              ("legacy_decision", legacy_decisions), ("legacy_review", legacy_reviews))
            for name, found in found_sets:
                for pair in found:
                    sources.setdefault(pair, set()).add(name)
            pairs = [classify_pair(library, maps, left, right, found)
                     for (left, right), found in sorted(sources.items())]
            have = {r[0] for r in cache.execute(
                "SELECT raw_sha256 FROM maps WHERE map_version = ? AND profile = ?",
                (content_map.MAP_VERSION, content_map.CONTENT_PROFILE_ID))}
            scope_files = library.files if new_files is None else {f: library.files[f] for f in new_files}
            mapped = sum(1 for row in scope_files.values() if row["fp_raw_sha256"] in have)
            unmappable = sum(1 for f, row in scope_files.items()
                             if row["fp_raw_sha256"] not in have and f in library.unmappable)
        finally:
            cache.close()
        _, items = (None, []) if recall else build_items(conn, hash_files=hash_quarantine)
    finally:
        conn.close()

    def judgeable(item):
        # What sweep-assess can take: a current keep and no post-patch human relation.
        return (item["inventory"].get("current_keep_file_id")
                and not {"human_relation_conflict", "human_relation_linked"} & set(item["reasons"]))

    volume_cases = []
    if house_dir is not None and not recall:
        # Same work, different volumes: organized as a volume group (분권),
        # never kept as loose copies. Cases a Folderling run would not group
        # by itself go to the AI as volume plans.
        import volume_review

        for case in volume_review.analyze_volume_cases(Path(db_path), house_dir=Path(house_dir)):
            if case["classification"] in ("review_required", "auto_ready"):
                volume_cases.append({
                    "case_id": case["case_id"], "source_revision": case["source_revision"],
                    "classification": case["classification"], "display_title": case["display_title"],
                    "file_ids": [item["file_id"] for item in case["items"]],
                    "target_folder_name": case["target_folder_name"],
                    "blocked_reasons": case["blocked_reasons"]})
    deferred = [item for item in items if item["category"] == "needs_ai"
                and "approved_folder_backfill" in item["reasons"]]
    quarantine_ops = [
        {"operation_id": item["operation_id"], "discard": item.get("discard"),
         "current_keep": item.get("current_keep"), "inventory": item["inventory"]}
        for item in deferred if judgeable(item)
    ]
    deferred_unjudgeable = [
        {"operation_id": item["operation_id"], "reasons": item["reasons"],
         "current_keep_file_id": item["inventory"].get("current_keep_file_id")}
        for item in deferred if not judgeable(item)
    ]
    review = [p for p in pairs if p["category"] in ("needs_ai", "auto_one_copy")]
    component_count = _components(review)
    counts = {category: 0 for category in CATEGORIES}
    for entry in pairs:
        counts[entry["category"]] += 1
    source_counts = {name: 0 for name in SOURCES}
    for entry in pairs:
        for name in entry["sources"]:
            source_counts[name] += 1
    reason_counts = {}
    for entry in pairs:
        if entry["category"] == "needs_ai":
            for reason in entry["reasons"]:
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
    inventory = [
        {k: entry[k] for k in ("left_file_id", "right_file_id", "left_raw_sha256",
                               "right_raw_sha256", "category")}
        for entry in pairs if entry["category"] in ("needs_ai", "auto_one_copy", "approved_pending")
    ] + [{"operation_id": op["operation_id"], **op["inventory"]} for op in quarantine_ops]
    manifest = policy_manifest.policy_manifest()
    return {
        "kind": "stage2_recall_inventory" if recall else "stage3_sweep_inventory",
        "tool_version": TOOL_VERSION,
        "read_only": True,
        "db": identity,
        "policy": manifest,
        "watermark": {
            "mode": "incremental_recall" if recall else "full_sweep",
            "since_ingest_operation_id": since,
            "new_file_count": len(new_files) if new_files is not None else None,
            "covered_ingest_operation_id": covered,
            "detection_policy_id": detection_id,
        },
        "coverage": {
            "active_files": len(library.files),
            "mapped_files": mapped,
            "unmapped_files": len(scope_files) - mapped - unmappable,
            "unmappable_files": unmappable,
            "title_group_overflow": title_overflow,
            "content_recall": recall_stats,
        },
        "source_counts": source_counts,
        "counts": counts,
        "needs_ai_reasons": dict(sorted(reason_counts.items())),
        "component_count": component_count,
        "quarantine_op_count": len(quarantine_ops),
        "inventory_sha256": hashlib.sha256(json.dumps(
            inventory, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
        "pairs": pairs,
        "quarantine_ops": quarantine_ops,
        "deferred_unjudgeable": deferred_unjudgeable,
        "volume_cases": volume_cases,
    }


def pair_packet(db_path, cache_path, left_id, right_id, *, context_lines=3,
                max_excerpt_chars=2_000, max_total_chars=40_000, edge_chars=600,
                max_file_bytes=64 * 1024 * 1024):
    """Bounded AI reading packet for one file pair, gaps located by the maps."""
    left_id, right_id = _canonical_pair(left_id, right_id)
    conn = open_readonly(db_path)
    try:
        identity = _db_identity(conn, db_path)
        library = _Library(conn)
        if left_id not in library.files or right_id not in library.files:
            raise QuarantineReviewError("both files must be active TXT/EPUB house files")
        cache = content_map.connect_cache(cache_path, create=False)
        try:
            library.attach_cache(cache)
            maps = _MapCache(cache)
            entry = classify_pair(library, maps, left_id, right_id, {"title"})
            left_map = maps.get(library.raw_sha(left_id))
            right_map = maps.get(library.raw_sha(right_id))
            features = {side: content_map.load_features(cache, library.raw_sha(fid)) if library.raw_sha(fid) else None
                        for side, fid in (("left", left_id), ("right", right_id))}
        finally:
            cache.close()
    finally:
        conn.close()
    result = {
        "kind": "stage3_pair_packet", "tool_version": TOOL_VERSION, "read_only": True,
        "db": identity, "pair": entry,
        "files": {side: {k: library.files[fid][k] for k in ("file_id", "canonical_path", "fp_raw_sha256", "ext")}
                  for side, fid in (("left", left_id), ("right", right_id))},
        "reading": {},
        "followup": "더 읽어야 하면 ai_review_tools.py로 범위를 넓힌다. 이 packet은 판정이나 실행 승인이 아니다.",
    }
    if left_map is None or right_map is None:
        result["reading"]["skipped"] = "content map missing"
        return result
    paths = {"left": library.files[left_id]["canonical_path"], "right": library.files[right_id]["canonical_path"]}
    if not all(p.lower().endswith(".txt") for p in paths.values()):
        # EPUB: the stored structure (metadata, spine titles and ranges, asset
        # references and member checksums) without unpacking the books again.
        result["reading"]["epub"] = {side: (f or {}).get("epub") for side, f in features.items()}
        result["reading"]["skipped"] = "TXT excerpts only; EPUB structure above, text via ai_review_tools.py"
        return result
    text_maps, used = {}, 0
    for side, file_id in (("left", left_id), ("right", right_id)):
        raw, encoding, text = _read_text(paths[side], library.files[file_id].get("fp_encoding"), max_file_bytes)
        if hashlib.sha256(raw).hexdigest() != library.raw_sha(file_id):
            raise QuarantineReviewError(f"{side} bytes changed since the fingerprint")
        text_maps[side] = _TextMap(text)
        result["reading"][side] = {"encoding": encoding, "raw_lines": len(text_maps[side].lines),
                                   "normalized_chars": text_maps[side].total,
                                   "edges": _edge_excerpts(text_maps[side], edge_chars)}
    excerpts = []
    for side, source_map, target_map in (("left", left_map, right_map), ("right", right_map, left_map)):
        compared = content_map.compare_maps(source_map, target_map)
        gaps = compared["gaps"]
        if compared["gaps_truncated"]:
            result["reading"].setdefault("gaps_truncated", {})[side] = compared["gap_count"]
        text = text_maps[side]
        for start, length in gaps:
            if used >= max_total_chars:
                excerpts.append({"side": side, "normalized_range": [start, start + length],
                                 "skipped": "packet character budget"})
                continue
            first, last = text.line_range(start, start + length)
            piece = text.excerpt(first, last, context=context_lines,
                                 max_chars=min(max_excerpt_chars, max_total_chars - used))
            excerpts.append({"side": side, "missing_from": "right" if side == "left" else "left",
                             "normalized_range": [start, start + length],
                             "chapter_before": text.chapter_before(first), **piece})
            used += len(piece["text"])
    result["reading"]["gap_excerpts"] = excerpts
    result["reading"]["excerpt_chars"] = used
    return result

