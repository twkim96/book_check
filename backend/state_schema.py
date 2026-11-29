"""Schema constants for the dedup decision database.

This module is declarative: importing it must never open or migrate SQLite.
"""

from __future__ import annotations


SCHEMA_VERSION = 20
ASSIGNMENT_STATES = (
    "unassigned",
    "managed",
    "legacy_unresolved",
    "decision_required",
)
FINAL_VERDICTS = (
    "same_content",
    "same_work_distinct_variant",
    "distinct_work",
)
REVIEW_STATES = ("pending", "deferred", "decided", "superseded")
OPERATION_STATES = (
    "planned",
    "fs_done",
    "db_done",
    "committed",
    "rolled_back",
    "stale",
    "failed",
)


REQUIRED_TABLES = frozenset({
    "settings",
    "works",
    "variants",
    "collision_groups",
    "collision_members",
    "files",
    "representatives",
    "decisions",
    "fingerprints",
    "anchor_payload_objects",
    "fingerprint_anchor_refs",
    "review_items",
    "pair_cache",
    "actual_runs",
    "operation_groups",
    "operations",
    "work_folders",
    "work_aliases",
    "work_management_events",
    "file_analysis",
    "catalog_titles",
    "catalog_platform_stats",
    "catalog_platform_tags",
    "review_batches",
    "ai_assessments",
    "quarantine_evidence",
    "quarantine_item_events",
    "quarantine_items",
    "recall_watermarks",
    "quarantine_intents",
})
REQUIRED_VIEWS = frozenset({
    "catalog_title_metrics",
})


ANCHOR_PAYLOAD_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS anchor_payload_objects (
    payload_hash TEXT PRIMARY KEY
        CHECK (LENGTH(payload_hash) = 64)
        CHECK (payload_hash NOT GLOB '*[^0-9a-f]*'),
    codec TEXT NOT NULL CHECK (codec = 'zlib-6-v1'),
    front_byte_length INTEGER NOT NULL CHECK (front_byte_length >= 0),
    tail_byte_length INTEGER NOT NULL CHECK (tail_byte_length >= 0),
    raw_length INTEGER NOT NULL CHECK (
        raw_length >= front_byte_length + tail_byte_length
    ),
    compressed_payload BLOB NOT NULL CHECK (LENGTH(compressed_payload) > 0),
    raw_checksum TEXT NOT NULL
        CHECK (raw_checksum = payload_hash),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS fingerprint_anchor_refs (
    fingerprint_id INTEGER PRIMARY KEY
        REFERENCES fingerprints(fingerprint_id) ON DELETE RESTRICT,
    payload_hash TEXT NOT NULL
        REFERENCES anchor_payload_objects(payload_hash) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS fingerprint_anchor_refs_payload_hash
ON fingerprint_anchor_refs(payload_hash);

CREATE TRIGGER IF NOT EXISTS anchor_payload_objects_no_update
BEFORE UPDATE ON anchor_payload_objects
BEGIN
    SELECT RAISE(ABORT, 'anchor payload objects are immutable');
END;

CREATE TRIGGER IF NOT EXISTS anchor_payload_objects_no_delete
BEFORE DELETE ON anchor_payload_objects
BEGIN
    SELECT RAISE(ABORT, 'anchor payload objects are immutable');
END;

CREATE TRIGGER IF NOT EXISTS fingerprint_anchor_refs_no_update
BEFORE UPDATE ON fingerprint_anchor_refs
BEGIN
    SELECT RAISE(ABORT, 'fingerprint anchor references are immutable');
END;

CREATE TRIGGER IF NOT EXISTS fingerprint_anchor_refs_no_delete
BEFORE DELETE ON fingerprint_anchor_refs
BEGIN
    SELECT RAISE(ABORT, 'fingerprint anchor references are immutable');
END;
"""


ANCHOR_PAYLOAD_STRICT_SCHEMA_SQL = f"""
CREATE TRIGGER IF NOT EXISTS fingerprints_insert_storage_guard
BEFORE INSERT ON fingerprints
BEGIN
    SELECT CASE
        WHEN file_check_writer_schema_version() != {SCHEMA_VERSION}
        THEN RAISE(ABORT, 'fingerprint writer schema mismatch')
    END;
    SELECT CASE
        WHEN COALESCE((
            SELECT value FROM settings
            WHERE key IN ('fingerprint_payload_migration_gate', 'quarantine_pipeline_migration_gate')
              AND value = 'active'
        ), '') = 'active'
        THEN RAISE(ABORT, 'state migration is active')
    END;
    SELECT CASE
        WHEN NEW.front_anchor IS NOT NULL OR NEW.tail_anchor IS NOT NULL
        THEN RAISE(ABORT, 'legacy fingerprint anchor writes are forbidden')
    END;
    SELECT CASE
        WHEN NEW.anchor_payload_state NOT IN ('none', 'present')
          OR (NEW.anchor_payload_state = 'none' AND NEW.anchor_payload_hash IS NOT NULL)
          OR (NEW.anchor_payload_state = 'present' AND NEW.anchor_payload_hash IS NULL)
        THEN RAISE(ABORT, 'invalid fingerprint anchor payload expectation')
    END;
END;

CREATE TRIGGER IF NOT EXISTS fingerprint_anchor_refs_expected_hash
BEFORE INSERT ON fingerprint_anchor_refs
BEGIN
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM fingerprints
            WHERE fingerprint_id = NEW.fingerprint_id
              AND anchor_payload_state = 'present'
              AND anchor_payload_hash = NEW.payload_hash
        )
        THEN RAISE(ABORT, 'fingerprint anchor reference differs from expected hash')
    END;
END;
"""


FILE_ANALYSIS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_analysis (
    file_id TEXT PRIMARY KEY REFERENCES files(file_id) ON DELETE CASCADE,
    normalizer_version TEXT NOT NULL,
    analyzed_name TEXT NOT NULL,
    core_title TEXT NOT NULL,
    readable_title TEXT NOT NULL,
    catalog_query_title TEXT NOT NULL,
    title_override_json TEXT,
    author TEXT,
    max_number INTEGER NOT NULL CHECK (max_number >= 0),
    effective_max INTEGER NOT NULL CHECK (effective_max >= 0),
    unit TEXT NOT NULL,
    complete INTEGER NOT NULL CHECK (complete IN (0, 1)),
    disambig INTEGER NOT NULL CHECK (disambig > 0),
    analyzed_size INTEGER NOT NULL CHECK (analyzed_size >= 0),
    analyzed_mtime_ns INTEGER NOT NULL CHECK (analyzed_mtime_ns >= 0),
    analyzed_ctime_ns INTEGER,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS file_analysis_core_title
ON file_analysis(core_title);
"""


PLATFORM_TEXT_FIELDS = (
    ("catalog_platform_authors", "author", "remote_author"),
    ("catalog_platform_synopses", "synopsis", "synopsis"),
)


def existing_platform_text_fields(conn):
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('catalog_platform_authors', 'catalog_platform_synopses')"
        )
    }
    return tuple(field for field in PLATFORM_TEXT_FIELDS if field[0] in tables)


CATALOG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS catalog_titles (
    title_key TEXT PRIMARY KEY,
    display_title TEXT NOT NULL,
    query_title TEXT NOT NULL,
    normalizer_version TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS catalog_platform_stats (
    title_key TEXT NOT NULL REFERENCES catalog_titles(title_key) ON DELETE CASCADE,
    platform TEXT NOT NULL CHECK (platform IN ('series', 'kakao', 'novelpia')),
    status TEXT NOT NULL CHECK (status IN ('ok', 'not_found', 'error', 'skipped')),
    remote_id TEXT,
    remote_title TEXT,
    remote_url TEXT,
    cover_url TEXT CHECK (cover_url IS NULL OR cover_url LIKE 'https://%'),
    download_count INTEGER CHECK (download_count IS NULL OR download_count >= 0),
    -- v8 compatibility column. New writes use download_count.
    interest_count INTEGER CHECK (interest_count IS NULL OR interest_count >= 0),
    view_count INTEGER CHECK (view_count IS NULL OR view_count >= 0),
    recommend_count INTEGER CHECK (recommend_count IS NULL OR recommend_count >= 0),
    rating REAL CHECK (rating IS NULL OR rating >= 0),
    rating_count INTEGER CHECK (rating_count IS NULL OR rating_count >= 0),
    genre TEXT,
    genre_collected_at TEXT,
    tags_collected_at TEXT,
    last_attempt_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_success_at TEXT,
    retry_after TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (title_key, platform)
);

CREATE INDEX IF NOT EXISTS catalog_platform_stats_refresh
ON catalog_platform_stats(platform, status, retry_after);

CREATE TABLE IF NOT EXISTS catalog_platform_tags (
    title_key TEXT NOT NULL,
    platform TEXT NOT NULL,
    tag TEXT NOT NULL CHECK (TRIM(tag) <> ''),
    position INTEGER NOT NULL CHECK (position >= 1),
    PRIMARY KEY (title_key, platform, tag),
    UNIQUE (title_key, platform, position),
    FOREIGN KEY (title_key, platform)
        REFERENCES catalog_platform_stats(title_key, platform)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS catalog_platform_tags_tag
ON catalog_platform_tags(tag);

DROP VIEW IF EXISTS catalog_title_metrics;
CREATE VIEW catalog_title_metrics AS
SELECT
    title.title_key,
    title.display_title,
    title.query_title,
    MAX(CASE WHEN stat.platform = 'series' THEN
        COALESCE(stat.download_count, stat.interest_count) END) AS series_download_count,
    MAX(CASE WHEN stat.platform = 'series' THEN stat.rating END) AS series_rating,
    MAX(CASE WHEN stat.platform = 'kakao' THEN stat.view_count END) AS kakao_view_count,
    MAX(CASE WHEN stat.platform = 'kakao' THEN stat.rating END) AS kakao_rating,
    MAX(CASE WHEN stat.platform = 'novelpia' THEN stat.view_count END) AS novelpia_view_count,
    MAX(CASE WHEN stat.platform = 'novelpia' THEN stat.recommend_count END) AS novelpia_recommend_count,
    MAX(CASE WHEN stat.platform = 'series' THEN stat.status END) AS series_status,
    MAX(CASE WHEN stat.platform = 'kakao' THEN stat.status END) AS kakao_status,
    MAX(CASE WHEN stat.platform = 'novelpia' THEN stat.status END) AS novelpia_status
FROM catalog_titles AS title
LEFT JOIN catalog_platform_stats AS stat ON stat.title_key = title.title_key
GROUP BY title.title_key, title.display_title, title.query_title;
"""


QUARANTINE_ITEM_STATES = (
    "pending_ai",
    "cleared",
    "hold_merge",
    "restore_planned",
    "human_review",
    "blocked",
    "purged",
    "restored",
)
QUARANTINE_TERMINAL_STATES = ("purged", "restored")
QUARANTINE_EVENT_ACTORS = (
    "migration", "writer", "ai_assessment", "user_approval", "system",
)
AI_ASSESSMENT_VERDICTS = (
    "one_copy_ok",
    "keep_direction_wrong",
    "both_preserve_variant",
    "distinct_work",
    "merge_needed",
    "foreign_insert",
    "technical_unresolved",
    "human_needed",
    "legacy_route",
)
REVIEW_BATCH_KINDS = ("quarantine_cleanup", "periodic_sweep", "migration_backfill")
QUARANTINE_OPERATION_ACTIONS = ("user_quarantine", "exact_quarantine", "human_quarantine")

_SHA_CHECK = "LENGTH({col}) = 64 AND {col} NOT GLOB '*[^0-9a-f]*'"


def _sha(col, *, nullable=True):
    check = _SHA_CHECK.format(col=col)
    return f"CHECK ({col} IS NULL OR ({check}))" if nullable else f"CHECK ({check})"


# Schema 20: append-only quarantine evidence, state projection with an event
# log, AI opinions, review batches and recall watermarks. Existing journal
# rows (operations, fingerprints, manifests) are never rewritten.
QUARANTINE_PIPELINE_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS review_batches (
    batch_id TEXT PRIMARY KEY CHECK (LENGTH(batch_id) BETWEEN 8 AND 80),
    kind TEXT NOT NULL CHECK (kind IN {REVIEW_BATCH_KINDS}),
    scope_json TEXT NOT NULL DEFAULT '{{}}',
    inventory_sha256 TEXT {_sha("inventory_sha256")},
    db_schema INTEGER NOT NULL,
    db_identity_json TEXT,
    code_commit TEXT,
    tool_version TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    result_json TEXT,
    report_path TEXT
);

CREATE TRIGGER IF NOT EXISTS review_batches_no_delete
BEFORE DELETE ON review_batches
BEGIN
    SELECT RAISE(ABORT, 'review batches are append-only');
END;

CREATE TRIGGER IF NOT EXISTS review_batches_finished_immutable
BEFORE UPDATE ON review_batches
WHEN OLD.finished_at IS NOT NULL
   OR NEW.batch_id IS NOT OLD.batch_id OR NEW.kind IS NOT OLD.kind
   OR NEW.scope_json IS NOT OLD.scope_json
   OR NEW.inventory_sha256 IS NOT OLD.inventory_sha256
   OR NEW.started_at IS NOT OLD.started_at
   OR NEW.db_schema IS NOT OLD.db_schema
   OR NEW.db_identity_json IS NOT OLD.db_identity_json
   OR NEW.code_commit IS NOT OLD.code_commit
   OR NEW.tool_version IS NOT OLD.tool_version
   OR NEW.policy_version IS NOT OLD.policy_version
BEGIN
    SELECT RAISE(ABORT, 'finished review batch or its scope is immutable');
END;

-- INSERT OR REPLACE would delete and re-insert without UPDATE/DELETE
-- triggers (recursive_triggers is off); refuse any insert over an existing key.
CREATE TRIGGER IF NOT EXISTS review_batches_no_replace
BEFORE INSERT ON review_batches
WHEN EXISTS (SELECT 1 FROM review_batches WHERE batch_id = NEW.batch_id)
BEGIN
    SELECT RAISE(ABORT, 'review batch already exists');
END;

CREATE TABLE IF NOT EXISTS ai_assessments (
    assessment_id INTEGER PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES review_batches(batch_id) ON DELETE RESTRICT,
    subject_kind TEXT NOT NULL CHECK (subject_kind IN ('quarantine_op', 'file_pair')),
    operation_id INTEGER REFERENCES operations(operation_id) ON DELETE RESTRICT,
    left_file_id TEXT NOT NULL REFERENCES files(file_id) ON DELETE RESTRICT,
    right_file_id TEXT NOT NULL REFERENCES files(file_id) ON DELETE RESTRICT,
    left_raw_sha256 TEXT NOT NULL {_sha("left_raw_sha256", nullable=False)},
    right_raw_sha256 TEXT NOT NULL {_sha("right_raw_sha256", nullable=False)},
    verdict TEXT NOT NULL CHECK (verdict IN {AI_ASSESSMENT_VERDICTS}),
    legacy_route TEXT CHECK (
        legacy_route IS NULL OR legacy_route IN ('human', 'preserve', 'ai_followup', 'resolved')
    ),
    preferred_file_id TEXT REFERENCES files(file_id) ON DELETE RESTRICT,
    reason TEXT NOT NULL CHECK (TRIM(reason) <> ''),
    read_ranges_json TEXT,
    machine_evidence_sha256 TEXT {_sha("machine_evidence_sha256")},
    evidence_path TEXT,
    evidence_sha256 TEXT {_sha("evidence_sha256")},
    policy_version TEXT NOT NULL,
    tool_version TEXT NOT NULL,
    legacy_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (left_file_id != right_file_id),
    CHECK (subject_kind != 'quarantine_op' OR operation_id IS NOT NULL),
    CHECK ((verdict = 'legacy_route') = (legacy_route IS NOT NULL)),
    CHECK (preferred_file_id IS NULL OR preferred_file_id IN (left_file_id, right_file_id))
);

CREATE INDEX IF NOT EXISTS ai_assessments_pair
ON ai_assessments(left_file_id, right_file_id);

CREATE INDEX IF NOT EXISTS ai_assessments_operation
ON ai_assessments(operation_id) WHERE operation_id IS NOT NULL;

CREATE TRIGGER IF NOT EXISTS ai_assessments_no_replace
BEFORE INSERT ON ai_assessments
WHEN NEW.assessment_id IS NOT NULL
 AND EXISTS (SELECT 1 FROM ai_assessments WHERE assessment_id = NEW.assessment_id)
BEGIN
    SELECT RAISE(ABORT, 'AI assessments are append-only');
END;

CREATE TRIGGER IF NOT EXISTS ai_assessments_no_update
BEFORE UPDATE ON ai_assessments
BEGIN
    SELECT RAISE(ABORT, 'AI assessments are append-only');
END;

CREATE TRIGGER IF NOT EXISTS ai_assessments_no_delete
BEFORE DELETE ON ai_assessments
BEGIN
    SELECT RAISE(ABORT, 'AI assessments are append-only');
END;

CREATE TABLE IF NOT EXISTS quarantine_evidence (
    operation_id INTEGER PRIMARY KEY REFERENCES operations(operation_id) ON DELETE RESTRICT,
    discard_file_id TEXT NOT NULL REFERENCES files(file_id) ON DELETE RESTRICT,
    keep_file_id TEXT REFERENCES files(file_id) ON DELETE RESTRICT,
    discard_fingerprint_id INTEGER NOT NULL
        REFERENCES fingerprints(fingerprint_id) ON DELETE RESTRICT,
    keep_fingerprint_id INTEGER REFERENCES fingerprints(fingerprint_id) ON DELETE RESTRICT,
    discard_raw_sha256 TEXT {_sha("discard_raw_sha256")},
    keep_raw_sha256 TEXT {_sha("keep_raw_sha256")},
    classification TEXT,
    auditor_version TEXT,
    configuration_hash TEXT,
    pair_policy_version TEXT,
    coordinate_mode TEXT,
    keep_selection_policy TEXT,
    forward_coverage_ppm INTEGER
        CHECK (forward_coverage_ppm IS NULL OR forward_coverage_ppm BETWEEN 0 AND 1000000),
    forward_source_chars INTEGER CHECK (forward_source_chars IS NULL OR forward_source_chars >= 0),
    forward_max_gap_chars INTEGER CHECK (forward_max_gap_chars IS NULL OR forward_max_gap_chars >= 0),
    reverse_coverage_ppm INTEGER
        CHECK (reverse_coverage_ppm IS NULL OR reverse_coverage_ppm BETWEEN 0 AND 1000000),
    reverse_source_chars INTEGER CHECK (reverse_source_chars IS NULL OR reverse_source_chars >= 0),
    reverse_max_gap_chars INTEGER CHECK (reverse_max_gap_chars IS NULL OR reverse_max_gap_chars >= 0),
    copy_selection_version TEXT,
    copy_selection_action TEXT,
    copy_selection_status TEXT,
    copy_selection_preferred_role TEXT
        CHECK (copy_selection_preferred_role IS NULL OR copy_selection_preferred_role IN ('discard', 'keep')),
    gaps_json TEXT CHECK (gaps_json IS NULL OR LENGTH(gaps_json) <= 65536),
    evidence_source TEXT NOT NULL
        CHECK (evidence_source IN ('commit', 'review_items', 'pair_cache', 'none')),
    evidence_sha256 TEXT NOT NULL {_sha("evidence_sha256", nullable=False)},
    completeness TEXT NOT NULL
        CHECK (completeness IN ('full', 'one_direction', 'backfilled', 'missing')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TRIGGER IF NOT EXISTS quarantine_evidence_operation_guard
BEFORE INSERT ON quarantine_evidence
BEGIN
    SELECT CASE
        WHEN EXISTS (SELECT 1 FROM quarantine_evidence WHERE operation_id = NEW.operation_id)
        THEN RAISE(ABORT, 'quarantine evidence is immutable')
        WHEN NOT EXISTS (
            SELECT 1 FROM operations
            WHERE operation_id = NEW.operation_id
              AND state = 'committed'
              AND action IN {QUARANTINE_OPERATION_ACTIONS}
              AND file_id = NEW.discard_file_id
              AND keep_file_id IS NEW.keep_file_id
              AND expected_fingerprint_id = NEW.discard_fingerprint_id
              AND expected_keep_fingerprint_id IS NEW.keep_fingerprint_id
        )
        THEN RAISE(ABORT, 'quarantine evidence differs from its operation')
    END;
END;

CREATE TRIGGER IF NOT EXISTS quarantine_evidence_no_update
BEFORE UPDATE ON quarantine_evidence
BEGIN
    SELECT RAISE(ABORT, 'quarantine evidence is immutable');
END;

CREATE TRIGGER IF NOT EXISTS quarantine_evidence_no_delete
BEFORE DELETE ON quarantine_evidence
BEGIN
    SELECT RAISE(ABORT, 'quarantine evidence is immutable');
END;

CREATE TABLE IF NOT EXISTS quarantine_item_events (
    event_id INTEGER PRIMARY KEY,
    operation_id INTEGER NOT NULL REFERENCES operations(operation_id) ON DELETE RESTRICT,
    from_state TEXT CHECK (from_state IS NULL OR from_state IN {QUARANTINE_ITEM_STATES}),
    to_state TEXT NOT NULL CHECK (to_state IN {QUARANTINE_ITEM_STATES}),
    reason TEXT NOT NULL CHECK (TRIM(reason) <> ''),
    batch_id TEXT REFERENCES review_batches(batch_id) ON DELETE RESTRICT,
    actor TEXT NOT NULL CHECK (actor IN {QUARANTINE_EVENT_ACTORS}),
    related_operation_id INTEGER REFERENCES operations(operation_id) ON DELETE RESTRICT,
    assessment_id INTEGER REFERENCES ai_assessments(assessment_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS quarantine_item_events_operation
ON quarantine_item_events(operation_id, event_id);

-- An event must describe a real transition of a committed quarantine: the
-- first one starts from nothing, later ones start from the current state,
-- and nothing follows a terminal state.
CREATE TRIGGER IF NOT EXISTS quarantine_item_events_valid
BEFORE INSERT ON quarantine_item_events
BEGIN
    SELECT CASE
        WHEN NEW.event_id IS NOT NULL
         AND EXISTS (SELECT 1 FROM quarantine_item_events WHERE event_id = NEW.event_id)
        THEN RAISE(ABORT, 'quarantine item events are append-only')
        WHEN NOT EXISTS (
            SELECT 1 FROM operations
            WHERE operation_id = NEW.operation_id AND state = 'committed'
              AND action IN {QUARANTINE_OPERATION_ACTIONS}
        )
        THEN RAISE(ABORT, 'quarantine item event requires a committed quarantine operation')
        WHEN NEW.from_state IS NULL
         AND EXISTS (SELECT 1 FROM quarantine_items WHERE operation_id = NEW.operation_id)
        THEN RAISE(ABORT, 'quarantine item already exists')
        WHEN NEW.from_state IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM quarantine_items
            WHERE operation_id = NEW.operation_id AND state = NEW.from_state
              AND state NOT IN {QUARANTINE_TERMINAL_STATES}
        )
        THEN RAISE(ABORT, 'quarantine item event does not start from the current state')
    END;
END;

CREATE TRIGGER IF NOT EXISTS quarantine_item_events_no_update
BEFORE UPDATE ON quarantine_item_events
BEGIN
    SELECT RAISE(ABORT, 'quarantine item events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS quarantine_item_events_no_delete
BEFORE DELETE ON quarantine_item_events
BEGIN
    SELECT RAISE(ABORT, 'quarantine item events are append-only');
END;

CREATE TABLE IF NOT EXISTS quarantine_items (
    operation_id INTEGER PRIMARY KEY REFERENCES operations(operation_id) ON DELETE RESTRICT,
    state TEXT NOT NULL CHECK (state IN {QUARANTINE_ITEM_STATES}),
    state_reason TEXT,
    current_keep_file_id TEXT REFERENCES files(file_id) ON DELETE RESTRICT,
    lineage_json TEXT,
    last_assessment_id INTEGER REFERENCES ai_assessments(assessment_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS quarantine_items_state
ON quarantine_items(state);

-- Every projection row and state change must be preceded by its event.
CREATE TRIGGER IF NOT EXISTS quarantine_items_insert_event
BEFORE INSERT ON quarantine_items
BEGIN
    SELECT CASE
        WHEN EXISTS (SELECT 1 FROM quarantine_items WHERE operation_id = NEW.operation_id)
        THEN RAISE(ABORT, 'quarantine item already exists')
        WHEN NOT EXISTS (
            SELECT 1 FROM operations
            WHERE operation_id = NEW.operation_id AND state = 'committed'
              AND action IN {QUARANTINE_OPERATION_ACTIONS}
        )
        THEN RAISE(ABORT, 'quarantine item requires a committed quarantine operation')
        WHEN NOT EXISTS (
            SELECT 1 FROM quarantine_item_events
            WHERE event_id = (
                SELECT MAX(event_id) FROM quarantine_item_events
                WHERE operation_id = NEW.operation_id
            )
              AND from_state IS NULL AND to_state = NEW.state
        )
        THEN RAISE(ABORT, 'quarantine item insert requires an initial event')
    END;
END;

CREATE TRIGGER IF NOT EXISTS quarantine_items_state_event
BEFORE UPDATE OF state ON quarantine_items
WHEN NEW.state IS NOT OLD.state
BEGIN
    SELECT CASE
        WHEN OLD.state IN {QUARANTINE_TERMINAL_STATES}
        THEN RAISE(ABORT, 'terminal quarantine item state is immutable')
        WHEN NOT EXISTS (
            SELECT 1 FROM quarantine_item_events
            WHERE event_id = (
                SELECT MAX(event_id) FROM quarantine_item_events
                WHERE operation_id = NEW.operation_id
            )
              AND from_state = OLD.state AND to_state = NEW.state
        )
        THEN RAISE(ABORT, 'quarantine item state change requires its event')
    END;
END;

-- Terminal items are frozen entirely, not only their state.
CREATE TRIGGER IF NOT EXISTS quarantine_items_terminal_immutable
BEFORE UPDATE ON quarantine_items
WHEN OLD.state IN {QUARANTINE_TERMINAL_STATES}
BEGIN
    SELECT RAISE(ABORT, 'terminal quarantine item state is immutable');
END;

CREATE TRIGGER IF NOT EXISTS quarantine_items_identity_immutable
BEFORE UPDATE OF operation_id, created_at ON quarantine_items
BEGIN
    SELECT RAISE(ABORT, 'quarantine item identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS quarantine_items_no_delete
BEFORE DELETE ON quarantine_items
BEGIN
    SELECT RAISE(ABORT, 'quarantine items are never deleted');
END;

CREATE TABLE IF NOT EXISTS recall_watermarks (
    scope TEXT PRIMARY KEY CHECK (scope IN ('incremental_recall', 'full_sweep')),
    detection_policy_version TEXT NOT NULL,
    last_batch_id TEXT REFERENCES review_batches(batch_id) ON DELETE RESTRICT,
    covered_ingest_operation_id INTEGER
        REFERENCES operations(operation_id) ON DELETE RESTRICT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TRIGGER IF NOT EXISTS recall_watermarks_no_replace
BEFORE INSERT ON recall_watermarks
WHEN EXISTS (SELECT 1 FROM recall_watermarks WHERE scope = NEW.scope)
BEGIN
    SELECT RAISE(ABORT, 'recall watermark exists; update it instead');
END;

CREATE TRIGGER IF NOT EXISTS recall_watermarks_no_delete
BEFORE DELETE ON recall_watermarks
BEGIN
    SELECT RAISE(ABORT, 'recall watermarks are never deleted');
END;

CREATE TRIGGER IF NOT EXISTS recall_watermarks_scope_immutable
BEFORE UPDATE OF scope ON recall_watermarks
WHEN NEW.scope IS NOT OLD.scope
BEGIN
    SELECT RAISE(ABORT, 'recall watermark scope is immutable');
END;

CREATE TRIGGER IF NOT EXISTS recall_watermarks_monotonic
BEFORE UPDATE ON recall_watermarks
WHEN NEW.detection_policy_version = OLD.detection_policy_version
 AND COALESCE(NEW.covered_ingest_operation_id, 0) < COALESCE(OLD.covered_ingest_operation_id, 0)
BEGIN
    SELECT RAISE(ABORT, 'recall watermark cannot move backwards under one policy');
END;

-- Durable intent recorded before a managed step, so a crash between its
-- journals can be finished with the same approval: the initial item state
-- of a quarantine about to commit, or a preferred-copy replacement whose
-- second move (quarantining the displaced keep) is still owed.
CREATE TABLE IF NOT EXISTS quarantine_intents (
    intent_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('item_state', 'replacement')),
    operation_id INTEGER NOT NULL REFERENCES operations(operation_id) ON DELETE RESTRICT,
    batch_id TEXT REFERENCES review_batches(batch_id) ON DELETE RESTRICT,
    assessment_id INTEGER REFERENCES ai_assessments(assessment_id) ON DELETE RESTRICT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS quarantine_intents_operation
ON quarantine_intents(kind, operation_id);

CREATE TRIGGER IF NOT EXISTS quarantine_intents_no_replace
BEFORE INSERT ON quarantine_intents
WHEN NEW.intent_id IS NOT NULL
 AND EXISTS (SELECT 1 FROM quarantine_intents WHERE intent_id = NEW.intent_id)
BEGIN
    SELECT RAISE(ABORT, 'quarantine intents are append-only');
END;

CREATE TRIGGER IF NOT EXISTS quarantine_intents_no_update
BEFORE UPDATE ON quarantine_intents
BEGIN
    SELECT RAISE(ABORT, 'quarantine intents are append-only');
END;

CREATE TRIGGER IF NOT EXISTS quarantine_intents_no_delete
BEFORE DELETE ON quarantine_intents
BEGIN
    SELECT RAISE(ABORT, 'quarantine intents are append-only');
END;

CREATE INDEX IF NOT EXISTS operations_parent
ON operations(parent_operation_id) WHERE parent_operation_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS operations_file_action
ON operations(file_id, action);

CREATE INDEX IF NOT EXISTS operations_keep_file
ON operations(keep_file_id) WHERE keep_file_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS review_items_pair
ON review_items(candidate_file_id, reference_file_id);
"""
QUARANTINE_PIPELINE_TRIGGERS = frozenset({
    "review_batches_no_delete", "review_batches_finished_immutable", "review_batches_no_replace",
    "ai_assessments_no_replace", "ai_assessments_no_update", "ai_assessments_no_delete",
    "quarantine_evidence_operation_guard", "quarantine_evidence_no_update", "quarantine_evidence_no_delete",
    "quarantine_item_events_valid", "quarantine_item_events_no_update", "quarantine_item_events_no_delete",
    "quarantine_items_insert_event", "quarantine_items_state_event", "quarantine_items_terminal_immutable",
    "quarantine_items_identity_immutable", "quarantine_items_no_delete",
    "recall_watermarks_no_replace", "recall_watermarks_no_delete", "recall_watermarks_scope_immutable",
    "recall_watermarks_monotonic",
    "quarantine_intents_no_replace", "quarantine_intents_no_update", "quarantine_intents_no_delete",
})
QUARANTINE_PIPELINE_INDEXES = frozenset({
    "ai_assessments_pair", "ai_assessments_operation", "quarantine_item_events_operation",
    "quarantine_items_state", "operations_parent", "operations_file_action", "operations_keep_file",
    "review_items_pair", "quarantine_intents_operation",
})
QUARANTINE_PIPELINE_TABLES = frozenset({
    "quarantine_intents",
    "review_batches",
    "ai_assessments",
    "quarantine_evidence",
    "quarantine_item_events",
    "quarantine_items",
    "recall_watermarks",
})


SCHEMA_SQL = f"""
CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE works (
    work_bucket_id INTEGER PRIMARY KEY,
    display_title TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE variants (
    variant_id INTEGER PRIMARY KEY,
    work_bucket_id INTEGER NOT NULL REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
    variant_kind TEXT NOT NULL DEFAULT 'base'
        CHECK (variant_kind IN ('base', 'revision', 'adult', 'translation', 'other')),
    label TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE collision_groups (
    group_id INTEGER PRIMARY KEY,
    core_key TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE files (
    file_id TEXT PRIMARY KEY,
    canonical_path TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    mtime_ns INTEGER NOT NULL CHECK (mtime_ns >= 0),
    dev INTEGER,
    ino INTEGER,
    ctime_ns INTEGER,
    last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    variant_id INTEGER REFERENCES variants(variant_id) ON DELETE RESTRICT,
    current_fingerprint_id INTEGER,
    assignment_state TEXT NOT NULL DEFAULT 'unassigned'
        CHECK (assignment_state IN {ASSIGNMENT_STATES}),
    assignment_origin TEXT
        CHECK (assignment_origin IS NULL OR assignment_origin IN ('human_decision', 'strong_match')),
    protected INTEGER NOT NULL DEFAULT 0 CHECK (protected IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    coordinate_kind TEXT,
    part_num INTEGER,
    part_den INTEGER CHECK (part_den IS NULL OR part_den > 0),
    volume_num INTEGER,
    volume_den INTEGER CHECK (volume_den IS NULL OR volume_den > 0),
    coordinate_symbol TEXT,
    coordinate_sort_key INTEGER,
    episode_start INTEGER,
    episode_end INTEGER,
    coordinate_raw TEXT,
    span_ambiguous INTEGER NOT NULL DEFAULT 0 CHECK (span_ambiguous IN (0, 1)),
    CHECK (assignment_state != 'managed' OR variant_id IS NOT NULL),
    CHECK (assignment_state != 'managed' OR assignment_origin IS NOT NULL),
    CHECK (assignment_state = 'managed' OR assignment_origin IS NULL),
    UNIQUE (file_id, variant_id),
    UNIQUE (file_id, current_fingerprint_id),
    FOREIGN KEY (current_fingerprint_id, file_id)
        REFERENCES fingerprints(fingerprint_id, file_id)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE fingerprints (
    fingerprint_id INTEGER PRIMARY KEY,
    file_id TEXT NOT NULL REFERENCES files(file_id) ON DELETE RESTRICT,
    canonical_path TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    mtime_ns INTEGER NOT NULL CHECK (mtime_ns >= 0),
    dev INTEGER,
    ino INTEGER,
    ctime_ns INTEGER,
    normalizer_version TEXT NOT NULL,
    fingerprint_version TEXT NOT NULL,
    analysis_policy_hash TEXT,
    raw_sha256 TEXT,
    normalized_sha256 TEXT,
    normalized_length INTEGER CHECK (normalized_length IS NULL OR normalized_length >= 0),
    encoding TEXT,
    status TEXT NOT NULL,
    front_anchor TEXT,
    tail_anchor TEXT,
    anchor_payload_state TEXT NOT NULL DEFAULT 'none'
        CHECK (anchor_payload_state IN ('none', 'present')),
    anchor_payload_hash TEXT
        REFERENCES anchor_payload_objects(payload_hash) ON DELETE RESTRICT
        CHECK (
            anchor_payload_hash IS NULL OR (
                LENGTH(anchor_payload_hash) = 64
                AND anchor_payload_hash NOT GLOB '*[^0-9a-f]*'
            )
        ),
    anchors_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (
        (anchor_payload_state = 'none' AND anchor_payload_hash IS NULL)
        OR
        (anchor_payload_state = 'present' AND anchor_payload_hash IS NOT NULL)
    ),
    UNIQUE (fingerprint_id, file_id),
    UNIQUE (file_id, canonical_path, size, mtime_ns, normalizer_version, fingerprint_version)
);

CREATE TRIGGER fingerprints_no_update
BEFORE UPDATE ON fingerprints
BEGIN
    SELECT RAISE(ABORT, 'fingerprints are immutable');
END;

CREATE TRIGGER fingerprints_no_delete
BEFORE DELETE ON fingerprints
BEGIN
    SELECT RAISE(ABORT, 'fingerprints are immutable');
END;

{ANCHOR_PAYLOAD_SCHEMA_SQL}
{ANCHOR_PAYLOAD_STRICT_SCHEMA_SQL}

CREATE TABLE collision_members (
    group_id INTEGER NOT NULL REFERENCES collision_groups(group_id) ON DELETE CASCADE,
    variant_id INTEGER NOT NULL REFERENCES variants(variant_id) ON DELETE RESTRICT,
    display_disambig INTEGER NOT NULL CHECK (display_disambig > 0),
    PRIMARY KEY (group_id, variant_id),
    UNIQUE (group_id, display_disambig)
);

CREATE TABLE representatives (
    variant_id INTEGER PRIMARY KEY REFERENCES variants(variant_id) ON DELETE RESTRICT,
    file_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (file_id, variant_id)
        REFERENCES files(file_id, variant_id)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE decisions (
    decision_id INTEGER PRIMARY KEY,
    left_work_id INTEGER NOT NULL REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
    left_variant_id INTEGER NOT NULL REFERENCES variants(variant_id) ON DELETE RESTRICT,
    right_work_id INTEGER NOT NULL REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
    right_variant_id INTEGER NOT NULL REFERENCES variants(variant_id) ON DELETE RESTRICT,
    left_file_id TEXT NOT NULL,
    right_file_id TEXT NOT NULL,
    left_fingerprint_id INTEGER NOT NULL,
    right_fingerprint_id INTEGER NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN {FINAL_VERDICTS}),
    decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    evidence_json TEXT,
    note TEXT,
    supersedes_decision_id INTEGER REFERENCES decisions(decision_id) ON DELETE RESTRICT,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    CHECK (left_file_id < right_file_id),
    FOREIGN KEY (left_fingerprint_id, left_file_id)
        REFERENCES fingerprints(fingerprint_id, file_id) ON DELETE RESTRICT,
    FOREIGN KEY (right_fingerprint_id, right_file_id)
        REFERENCES fingerprints(fingerprint_id, file_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX decisions_one_active_pair
ON decisions(left_file_id, right_file_id) WHERE active = 1;

CREATE TABLE review_items (
    review_id INTEGER PRIMARY KEY,
    candidate_file_id TEXT NOT NULL,
    reference_file_id TEXT NOT NULL,
    left_fingerprint_id INTEGER NOT NULL,
    right_fingerprint_id INTEGER NOT NULL,
    classification TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN {REVIEW_STATES}),
    decision_id INTEGER REFERENCES decisions(decision_id) ON DELETE RESTRICT,
    queue_path TEXT,
    evidence_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (candidate_file_id != reference_file_id),
    CHECK (state != 'decided' OR decision_id IS NOT NULL),
    FOREIGN KEY (left_fingerprint_id, candidate_file_id)
        REFERENCES fingerprints(fingerprint_id, file_id) ON DELETE RESTRICT,
    FOREIGN KEY (right_fingerprint_id, reference_file_id)
        REFERENCES fingerprints(fingerprint_id, file_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX review_one_open_pair
ON review_items(candidate_file_id, reference_file_id, left_fingerprint_id, right_fingerprint_id)
WHERE state IN ('pending', 'deferred');

CREATE TABLE pair_cache (
    left_fingerprint_id INTEGER NOT NULL REFERENCES fingerprints(fingerprint_id) ON DELETE RESTRICT,
    right_fingerprint_id INTEGER NOT NULL REFERENCES fingerprints(fingerprint_id) ON DELETE RESTRICT,
    auditor_version TEXT NOT NULL,
    configuration_hash TEXT NOT NULL,
    classification TEXT NOT NULL,
    evidence_json TEXT,
    completed INTEGER NOT NULL CHECK (completed IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (left_fingerprint_id < right_fingerprint_id),
    PRIMARY KEY (
        left_fingerprint_id, right_fingerprint_id, auditor_version, configuration_hash
    )
);

CREATE TABLE actual_runs (
    run_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('approved', 'active', 'finished', 'failed', 'cancelled')),
    house_root TEXT NOT NULL,
    temp_root TEXT NOT NULL,
    backup_path TEXT NOT NULL,
    backup_sha256 TEXT NOT NULL,
    backup_dev INTEGER,
    backup_ino INTEGER,
    backup_ctime_ns INTEGER,
    backup_size INTEGER,
    backup_mtime_ns INTEGER,
    manifest_path TEXT,
    manifest_sha256 TEXT,
    manifest_dev INTEGER,
    manifest_ino INTEGER,
    manifest_ctime_ns INTEGER,
    manifest_size INTEGER,
    manifest_mtime_ns INTEGER,
    activation_claim TEXT,
    approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    activated_at TEXT,
    finished_at TEXT,
    error TEXT
);

CREATE TABLE operation_groups (
    group_id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES actual_runs(run_id) ON DELETE RESTRICT,
    action TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('planned', 'fs_done', 'db_done', 'committed', 'rolled_back', 'stale', 'failed')
    ),
    source_path TEXT,
    dest_path TEXT,
    item_count INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    plan_sha256 TEXT NOT NULL,
    manifest_path TEXT,
    source_manifest_json TEXT,
    source_dev INTEGER,
    source_ino INTEGER,
    source_ctime_ns INTEGER,
    destination_dev INTEGER,
    destination_ino INTEGER,
    destination_ctime_ns INTEGER,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX operation_groups_run_state
ON operation_groups(run_id, state);

CREATE TABLE work_folders (
    folder_id INTEGER PRIMARY KEY,
    work_bucket_id INTEGER NOT NULL REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
    canonical_path TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL CHECK (role IN ('primary', 'edition', 'auxiliary')),
    state TEXT NOT NULL CHECK (state IN ('planned', 'active', 'retired', 'failed')),
    operation_group_id INTEGER REFERENCES operation_groups(group_id) ON DELETE RESTRICT,
    dev INTEGER,
    ino INTEGER,
    ctime_ns INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX work_folders_work_state
ON work_folders(work_bucket_id, state, role);

CREATE UNIQUE INDEX work_folders_one_primary
ON work_folders(work_bucket_id)
WHERE state = 'active' AND role = 'primary';

CREATE TABLE work_aliases (
    alias_id INTEGER PRIMARY KEY,
    alias_kind TEXT NOT NULL CHECK (
        alias_kind IN ('core_title', 'readable_title', 'folder_name')
    ),
    alias_key TEXT NOT NULL,
    alias_display TEXT NOT NULL,
    work_bucket_id INTEGER NOT NULL REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
    preferred_folder_id INTEGER REFERENCES work_folders(folder_id) ON DELETE RESTRICT,
    origin TEXT NOT NULL DEFAULT 'human_decision'
        CHECK (origin IN ('human_decision', 'strong_match')),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    supersedes_alias_id INTEGER REFERENCES work_aliases(alias_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX work_aliases_one_active_key
ON work_aliases(alias_kind, alias_key) WHERE active = 1;

CREATE INDEX work_aliases_work_active
ON work_aliases(work_bucket_id, active, alias_kind);

CREATE TABLE work_management_events (
    event_id INTEGER PRIMARY KEY,
    action TEXT NOT NULL,
    source_work_id INTEGER REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
    target_work_id INTEGER REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
    plan_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'local_user',
    supersedes_event_id INTEGER
        REFERENCES work_management_events(event_id) ON DELETE RESTRICT,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX work_management_events_work
ON work_management_events(source_work_id, target_work_id, created_at);

CREATE TABLE operations (
    operation_id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    action TEXT NOT NULL,
    source_path TEXT NOT NULL,
    dest_path TEXT,
    quarantine_path TEXT,
    file_id TEXT NOT NULL REFERENCES files(file_id) ON DELETE RESTRICT,
    keep_file_id TEXT REFERENCES files(file_id) ON DELETE RESTRICT,
    expected_size INTEGER NOT NULL CHECK (expected_size >= 0),
    expected_mtime_ns INTEGER NOT NULL CHECK (expected_mtime_ns >= 0),
    expected_fingerprint_id INTEGER NOT NULL REFERENCES fingerprints(fingerprint_id) ON DELETE RESTRICT,
    expected_keep_fingerprint_id INTEGER REFERENCES fingerprints(fingerprint_id) ON DELETE RESTRICT,
    parent_operation_id INTEGER REFERENCES operations(operation_id) ON DELETE RESTRICT,
    operation_group_id INTEGER REFERENCES operation_groups(group_id) ON DELETE RESTRICT,
    source_dev INTEGER,
    source_ino INTEGER,
    source_ctime_ns INTEGER,
    source_sha256 TEXT,
    destination_dev INTEGER,
    destination_ino INTEGER,
    destination_ctime_ns INTEGER,
    destination_size INTEGER,
    destination_mtime_ns INTEGER,
    destination_sha256 TEXT,
    state TEXT NOT NULL DEFAULT 'planned' CHECK (state IN {OPERATION_STATES}),
    error TEXT,
    purged_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX operations_group_state
ON operations(operation_group_id, state);

{FILE_ANALYSIS_SCHEMA_SQL}

{CATALOG_SCHEMA_SQL}

{QUARANTINE_PIPELINE_SCHEMA_SQL}

INSERT INTO settings(key, value) VALUES ('actual_mutation_enabled', '0');
-- A database created at this schema has no pre-patch history: every decision is post-patch.
INSERT INTO settings(key, value) VALUES ('quarantine_pipeline_cutoff', '{{"decision_id": 0, "operation_id": 0}}');
PRAGMA user_version = {SCHEMA_VERSION};
"""
