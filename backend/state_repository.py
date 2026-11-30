"""SQLite connection, schema migration, and transaction primitives.

The repository owns storage mechanics only. Actual-run authorization, mutation
journals, recovery decisions, and Doctor policy remain together in
``decision_store`` so their fail-closed state machine is not fragmented.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from fingerprint_payloads import (
    anchor_payload_storage_stats,
    migrate_legacy_anchor_payloads,
    validate_anchor_payload_storage,
)
from state_schema import (
    ANCHOR_PAYLOAD_SCHEMA_SQL,
    ANCHOR_PAYLOAD_STRICT_SCHEMA_SQL,
    CATALOG_SCHEMA_SQL,
    FILE_ANALYSIS_SCHEMA_SQL,
    QUARANTINE_PIPELINE_INDEXES,
    QUARANTINE_PIPELINE_SCHEMA_SQL,
    QUARANTINE_PIPELINE_TABLES,
    QUARANTINE_PIPELINE_TRIGGERS,
    REQUIRED_TABLES,
    REQUIRED_VIEWS,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)


DEFAULT_BUSY_TIMEOUT_MS = 5_000


def _connection_main_path(conn):
    rows = conn.execute("PRAGMA database_list").fetchall()
    main_path = next(row[2] for row in rows if row[1] == "main")
    return str(Path(main_path).expanduser().resolve())



def connect_state_db(
    path: os.PathLike | str, *, create: bool = False, check_same_thread: bool = True,
) -> sqlite3.Connection:
    db_path = Path(path)
    if create:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    elif not db_path.is_file():
        raise FileNotFoundError(db_path)

    conn = sqlite3.connect(
        str(db_path), timeout=DEFAULT_BUSY_TIMEOUT_MS / 1000,
        check_same_thread=check_same_thread,
    )
    conn.row_factory = sqlite3.Row
    # Schema v19 INSERT triggers call this connection-local function.  A writer
    # from 1.5.0 or older has no such function and therefore fails before it can
    # append a legacy/misdeclared immutable fingerprint to a current database.
    conn.create_function(
        "file_check_writer_schema_version", 0, lambda: SCHEMA_VERSION
    )
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _execute_sql_script(conn: sqlite3.Connection, script: str) -> None:
    """Execute DDL without sqlite3.executescript's implicit COMMIT."""
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statement = pending.strip()
            pending = ""
            if statement:
                conn.execute(statement)
    if pending.strip():
        raise RuntimeError("incomplete SQLite schema statement")


def _migrate_anchor_payload_schema_connection(
    conn: sqlite3.Connection,
    source_version: int,
    *,
    legacy_anchor_expectations: dict[int, str | None] | None = None,
    activate_writer_gate: bool = False,
) -> dict:
    """Upgrade schema 17/18 to 19 inside the caller's writer transaction.

    The caller must hold ``BEGIN IMMEDIATE`` continuously from its pre-migration
    snapshot and verified backup through this function's eventual commit.
    """
    if source_version not in (17, 18):
        raise RuntimeError(
            f"fingerprint payload migration requires schema 17 or 18, got {source_version}"
        )
    if not conn.in_transaction:
        raise RuntimeError("fingerprint payload migration requires an active transaction")
    conn.execute("DROP TRIGGER IF EXISTS fingerprints_insert_storage_guard")
    conn.execute("DROP TRIGGER IF EXISTS fingerprint_anchor_refs_expected_hash")
    if activate_writer_gate:
        conn.execute(
            """
            INSERT INTO settings(key, value, updated_at)
            VALUES ('fingerprint_payload_migration_gate', 'active', CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value, updated_at = excluded.updated_at
            """
        )

    if source_version == 17:
        _execute_sql_script(conn, ANCHOR_PAYLOAD_SCHEMA_SQL)
        migration = migrate_legacy_anchor_payloads(conn)
        validate_anchor_payload_storage(conn, verify_payloads=True)
    else:
        if legacy_anchor_expectations is None:
            raise RuntimeError(
                "schema v18 migration requires a verified schema-v17 anchor backup"
            )
        legacy_row = conn.execute(
            """
            SELECT fingerprint_id FROM fingerprints
            WHERE front_anchor IS NOT NULL OR tail_anchor IS NOT NULL
            LIMIT 1
            """
        ).fetchone()
        if legacy_row is not None:
            raise RuntimeError(
                f"schema v18 contains forbidden legacy anchors: {legacy_row[0]}"
            )
        migration = {
            "fingerprints_scanned": int(
                conn.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0]
            ),
            **anchor_payload_storage_stats(conn),
        }
        if len(legacy_anchor_expectations) != migration["fingerprints_scanned"]:
            raise RuntimeError(
                "schema-v17 evidence fingerprint count differs from schema-v18 DB"
            )

    if legacy_anchor_expectations is not None:
        for fingerprint_id, expected_hash in legacy_anchor_expectations.items():
            current = conn.execute(
                """
                SELECT fp.fingerprint_id, ref.payload_hash
                FROM fingerprints AS fp
                LEFT JOIN fingerprint_anchor_refs AS ref
                  ON ref.fingerprint_id = fp.fingerprint_id
                WHERE fp.fingerprint_id = ?
                """,
                (fingerprint_id,),
            ).fetchone()
            if current is None:
                raise RuntimeError(
                    f"legacy fingerprint is missing from current DB: {fingerprint_id}"
                )
            if current["payload_hash"] != expected_hash:
                raise RuntimeError(
                    "legacy backup/current payload mapping mismatch: "
                    f"fingerprint_id={fingerprint_id}"
                )

    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(fingerprints)")
    }
    if "anchor_payload_state" not in columns:
        conn.execute(
            "ALTER TABLE fingerprints ADD COLUMN anchor_payload_state TEXT "
            "NOT NULL DEFAULT 'none' CHECK (anchor_payload_state IN ('none', 'present'))"
        )
    if "anchor_payload_hash" not in columns:
        conn.execute(
            "ALTER TABLE fingerprints ADD COLUMN anchor_payload_hash TEXT "
            "REFERENCES anchor_payload_objects(payload_hash) ON DELETE RESTRICT "
            "CHECK (anchor_payload_hash IS NULL OR (LENGTH(anchor_payload_hash) = 64 "
            "AND anchor_payload_hash NOT GLOB '*[^0-9a-f]*'))"
        )

    conn.execute("DROP TRIGGER IF EXISTS fingerprints_no_update")
    conn.execute("DROP TRIGGER IF EXISTS fingerprints_no_delete")
    conn.execute(
        """
        UPDATE fingerprints
        SET anchor_payload_state = CASE
                WHEN EXISTS (
                    SELECT 1 FROM fingerprint_anchor_refs AS ref
                    WHERE ref.fingerprint_id = fingerprints.fingerprint_id
                ) THEN 'present' ELSE 'none' END,
            anchor_payload_hash = (
                SELECT ref.payload_hash FROM fingerprint_anchor_refs AS ref
                WHERE ref.fingerprint_id = fingerprints.fingerprint_id
            ),
            front_anchor = NULL,
            tail_anchor = NULL
        """
    )
    conn.execute(
        """
        CREATE TRIGGER fingerprints_no_update
        BEFORE UPDATE ON fingerprints
        BEGIN
            SELECT RAISE(ABORT, 'fingerprints are immutable');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER fingerprints_no_delete
        BEFORE DELETE ON fingerprints
        BEGIN
            SELECT RAISE(ABORT, 'fingerprints are immutable');
        END
        """
    )
    _execute_sql_script(conn, ANCHOR_PAYLOAD_STRICT_SCHEMA_SQL)

    conn.execute(
        """
        UPDATE actual_runs
        SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
            error = 'schema v19 migration invalidated unfinished authorization'
        WHERE state IN ('approved', 'active')
        """
    )
    conn.execute(
        "DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')"
    )
    conn.execute(
        "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
        "WHERE key = 'actual_mutation_enabled'"
    )
    conn.execute(
        """
        INSERT INTO settings(key, value, updated_at)
        VALUES ('anchor_payload_storage', 'content-addressed-zlib-v2', CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value, updated_at = excluded.updated_at
        """
    )
    conn.execute("PRAGMA user_version = 19")
    validate_anchor_payload_storage(conn, verify_payloads=True)
    return migration



def _migrate_quarantine_pipeline_schema_connection(
    conn: sqlite3.Connection,
    *,
    migration_id: str,
) -> dict:
    """Upgrade schema 19 to 20 inside the caller's writer transaction.

    Adds the quarantine pipeline tables and journal indexes, re-arms the
    fingerprint writer guard for the new writer version, and backfills
    ``quarantine_items`` for every committed quarantine operation, evidence
    for the undisposed ones and the legacy AI opinions. Existing rows are
    only read. The caller holds ``BEGIN IMMEDIATE`` from its verified backup
    through the commit.
    """
    if not conn.in_transaction:
        raise RuntimeError("quarantine pipeline migration requires an active transaction")
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version != 19:
        raise RuntimeError(
            f"quarantine pipeline migration requires schema 19, got {version}"
        )
    # The schema-19 guard pins the writer version to 19; re-create it so that
    # schema-20 writers may append fingerprints and older writers fail closed.
    conn.execute("DROP TRIGGER IF EXISTS fingerprints_insert_storage_guard")
    conn.execute("DROP TRIGGER IF EXISTS fingerprint_anchor_refs_expected_hash")
    _execute_sql_script(conn, ANCHOR_PAYLOAD_STRICT_SCHEMA_SQL)
    _execute_sql_script(conn, QUARANTINE_PIPELINE_SCHEMA_SQL)
    import quarantine_pipeline

    batch_id = quarantine_pipeline.create_batch(
        conn,
        kind="migration_backfill",
        batch_id=f"migration_backfill-{migration_id}",
        tool_version=quarantine_pipeline.PIPELINE_VERSION,
        policy_version="schema-20-backfill",
        scope={"source_schema": 19},
        db_schema=SCHEMA_VERSION,
    )
    result = quarantine_pipeline.backfill(conn, batch_id=batch_id)
    result["cutoff"] = quarantine_pipeline.record_cutoff(conn)
    quarantine_pipeline.finish_batch(conn, batch_id, result=result)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    quarantine_pipeline.verify_projection(conn)
    return {"batch_id": batch_id, **result}


def connect_state_db_readonly(
    path: os.PathLike | str, *, attempts: int = 3
) -> sqlite3.Connection:
    db_path = Path(path).resolve()
    attempts = max(1, int(attempts))
    conn = None
    for attempt in range(attempts):
        if not db_path.is_file():
            if attempt + 1 == attempts:
                raise FileNotFoundError(db_path)
        else:
            try:
                conn = sqlite3.connect(
                    sqlite_file_uri(db_path, "mode=ro"),
                    uri=True,
                    timeout=DEFAULT_BUSY_TIMEOUT_MS / 1000,
                )
                break
            except sqlite3.OperationalError:
                if attempt + 1 == attempts:
                    raise
        time.sleep((0.1, 0.25)[min(attempt, 1)])
    if conn is None:  # pragma: no cover - loop exits by connect or exception
        raise sqlite3.OperationalError(f"unable to open read-only database: {db_path}")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS}")
    return conn



def initialize_state_db(
    path: os.PathLike | str,
    *,
    migrate: bool = False,
    check_integrity: bool = True,
    _validate_schema=None,
) -> sqlite3.Connection:
    """Open/create the state DB; upgrade an existing DB only with explicit consent.

    Callers that pass ``migrate=True`` must first create a verified SQLite backup.
    This keeps Scanner/auditor/read workflows from silently invalidating an active
    one-button authorization as a side effect of merely opening an older DB.
    """
    schema_validator = _validate_schema or validate_schema
    conn = connect_state_db(path, create=True)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, SCHEMA_VERSION) and not migrate:
        conn.close()
        raise RuntimeError(
            "state DB schema migration required: "
            f"current={version}, expected={SCHEMA_VERSION}; "
            "use a backup-owning migration entry point"
        )
    if version == 0:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    elif version == 1:
        conn.executescript(
            """
            CREATE TABLE actual_runs (
                run_id TEXT PRIMARY KEY,
                state TEXT NOT NULL CHECK (state IN ('approved', 'active', 'finished', 'failed', 'cancelled')),
                house_root TEXT NOT NULL,
                temp_root TEXT NOT NULL,
                backup_path TEXT NOT NULL,
                backup_sha256 TEXT NOT NULL,
                manifest_path TEXT,
                manifest_sha256 TEXT,
                approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                activated_at TEXT,
                finished_at TEXT,
                error TEXT
            );
            DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup');
            UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP
            WHERE key = 'actual_mutation_enabled';
            PRAGMA user_version = 2;
            """
        )
        conn.commit()
        version = 2
    if version == 2:
        actual_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(actual_runs)")
        }
        for name, declaration in (
            ("backup_dev", "INTEGER"),
            ("backup_ino", "INTEGER"),
            ("backup_size", "INTEGER"),
            ("backup_mtime_ns", "INTEGER"),
            ("manifest_dev", "INTEGER"),
            ("manifest_ino", "INTEGER"),
            ("manifest_size", "INTEGER"),
            ("manifest_mtime_ns", "INTEGER"),
            ("activation_claim", "TEXT"),
        ):
            if name not in actual_columns:
                conn.execute(f"ALTER TABLE actual_runs ADD COLUMN {name} {declaration}")
        operation_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(operations)")
        }
        if "parent_operation_id" not in operation_columns:
            conn.execute(
                "ALTER TABLE operations ADD COLUMN parent_operation_id INTEGER "
                "REFERENCES operations(operation_id) ON DELETE RESTRICT"
            )
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v3 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
        version = 3
    if version == 3:
        operation_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(operations)")
        }
        for name, declaration in (
            ("source_dev", "INTEGER"),
            ("source_ino", "INTEGER"),
            ("source_ctime_ns", "INTEGER"),
            ("source_sha256", "TEXT"),
            ("destination_dev", "INTEGER"),
            ("destination_ino", "INTEGER"),
            ("destination_ctime_ns", "INTEGER"),
            ("destination_size", "INTEGER"),
            ("destination_mtime_ns", "INTEGER"),
            ("destination_sha256", "TEXT"),
        ):
            if name not in operation_columns:
                conn.execute(f"ALTER TABLE operations ADD COLUMN {name} {declaration}")
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v4 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
        version = 4
    if version == 4:
        fingerprint_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(fingerprints)")
        }
        if "analysis_policy_hash" not in fingerprint_columns:
            conn.execute("ALTER TABLE fingerprints ADD COLUMN analysis_policy_hash TEXT")
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v5 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 5")
        conn.commit()
        version = 5
    if version == 5:
        for table in ("files", "fingerprints"):
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name in ("dev", "ino", "ctime_ns"):
                if name not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} INTEGER")
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v6 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 6")
        conn.commit()
        version = 6
    if version == 6:
        actual_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(actual_runs)")
        }
        for name in ("backup_ctime_ns", "manifest_ctime_ns"):
            if name not in actual_columns:
                conn.execute(f"ALTER TABLE actual_runs ADD COLUMN {name} INTEGER")
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v7 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
        version = 7
    if version == 7:
        conn.executescript(CATALOG_SCHEMA_SQL)
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v8 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 8")
        conn.commit()
        version = 8
    if version == 8:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(catalog_platform_stats)")
        }
        if "download_count" not in columns:
            conn.execute(
                "ALTER TABLE catalog_platform_stats ADD COLUMN download_count INTEGER "
                "CHECK (download_count IS NULL OR download_count >= 0)"
            )
        conn.execute(
            "UPDATE catalog_platform_stats SET download_count = interest_count "
            "WHERE download_count IS NULL AND interest_count IS NOT NULL"
        )
        conn.executescript(CATALOG_SCHEMA_SQL)
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v9 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 9")
        conn.commit()
        version = 9
    if version == 9:
        conn.executescript(FILE_ANALYSIS_SCHEMA_SQL)
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v10 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 10")
        conn.commit()
        version = 10
    if version == 10:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(file_analysis)")}
        if "title_override_json" not in columns:
            conn.execute("ALTER TABLE file_analysis ADD COLUMN title_override_json TEXT")
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v11 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 11")
        conn.commit()
        version = 11
    if version == 11:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS operation_groups (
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
            CREATE INDEX IF NOT EXISTS operation_groups_run_state
            ON operation_groups(run_id, state);
            CREATE TABLE IF NOT EXISTS work_folders (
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
            CREATE INDEX IF NOT EXISTS work_folders_work_state
            ON work_folders(work_bucket_id, state, role);
            CREATE UNIQUE INDEX IF NOT EXISTS work_folders_one_primary
            ON work_folders(work_bucket_id)
            WHERE state = 'active' AND role = 'primary';
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v12 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active');
            DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup');
            UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP
            WHERE key = 'actual_mutation_enabled';
            PRAGMA user_version = 12;
            """
        )
        conn.commit()
        version = 12
    if version == 12:
        work_columns = {row[1] for row in conn.execute("PRAGMA table_info(works)")}
        if "status" not in work_columns:
            conn.execute(
                "ALTER TABLE works ADD COLUMN status TEXT NOT NULL DEFAULT 'active' "
                "CHECK (status IN ('active', 'retired'))"
            )
        variant_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(variants)")
        }
        if "status" not in variant_columns:
            conn.execute(
                "ALTER TABLE variants ADD COLUMN status TEXT NOT NULL DEFAULT 'active' "
                "CHECK (status IN ('active', 'retired'))"
            )
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS work_aliases (
                alias_id INTEGER PRIMARY KEY,
                alias_kind TEXT NOT NULL CHECK (
                    alias_kind IN ('core_title', 'readable_title', 'folder_name')
                ),
                alias_key TEXT NOT NULL,
                alias_display TEXT NOT NULL,
                work_bucket_id INTEGER NOT NULL
                    REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
                preferred_folder_id INTEGER
                    REFERENCES work_folders(folder_id) ON DELETE RESTRICT,
                origin TEXT NOT NULL DEFAULT 'human_decision'
                    CHECK (origin IN ('human_decision', 'strong_match')),
                active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                supersedes_alias_id INTEGER
                    REFERENCES work_aliases(alias_id) ON DELETE RESTRICT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE UNIQUE INDEX IF NOT EXISTS work_aliases_one_active_key
            ON work_aliases(alias_kind, alias_key) WHERE active = 1;
            CREATE INDEX IF NOT EXISTS work_aliases_work_active
            ON work_aliases(work_bucket_id, active, alias_kind);
            CREATE TABLE IF NOT EXISTS work_management_events (
                event_id INTEGER PRIMARY KEY,
                action TEXT NOT NULL,
                source_work_id INTEGER
                    REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
                target_work_id INTEGER
                    REFERENCES works(work_bucket_id) ON DELETE RESTRICT,
                plan_sha256 TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                actor TEXT NOT NULL DEFAULT 'local_user',
                supersedes_event_id INTEGER
                    REFERENCES work_management_events(event_id) ON DELETE RESTRICT,
                active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS work_management_events_work
            ON work_management_events(source_work_id, target_work_id, created_at);
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v13 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active');
            DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup');
            UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP
            WHERE key = 'actual_mutation_enabled';
            PRAGMA user_version = 13;
            """
        )
        conn.commit()
        version = 13
    if version == 13:
        operation_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(operations)")
        }
        if "operation_group_id" not in operation_columns:
            conn.execute(
                "ALTER TABLE operations ADD COLUMN operation_group_id INTEGER "
                "REFERENCES operation_groups(group_id) ON DELETE RESTRICT"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS operations_group_state "
            "ON operations(operation_group_id, state)"
        )
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v14 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 14")
        conn.commit()
        version = 14
    if version == 14:
        # v1.2.7 title cleanup deliberately created a fresh intake identity,
        # but early runs left the inactive historical row on its former real
        # house path.  ``files.canonical_path`` is globally unique, so a later
        # intake materializing to that path could move the file successfully
        # and then fail its DB commit.  Modern title requeue code already uses
        # ``retired_canonical_path``; migrate every proven legacy tombstone once.
        retire_legacy_title_requeue_path_owners(conn)
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v15 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute("DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')")
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 15")
        conn.commit()
        version = 15
    if version == 15:
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(catalog_platform_stats)")
        }
        for name in ("genre", "genre_collected_at", "tags_collected_at"):
            if name not in columns:
                conn.execute(
                    f"ALTER TABLE catalog_platform_stats ADD COLUMN {name} TEXT"
                )
        conn.executescript(CATALOG_SCHEMA_SQL)
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v16 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute(
            "DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')"
        )
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 16")
        conn.commit()
        version = 16
    if version == 16:
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(catalog_platform_stats)")
        }
        if "cover_url" not in columns:
            conn.execute(
                "ALTER TABLE catalog_platform_stats ADD COLUMN cover_url TEXT "
                "CHECK (cover_url IS NULL OR cover_url LIKE 'https://%')"
            )
        conn.executescript(CATALOG_SCHEMA_SQL)
        conn.execute(
            """
            UPDATE actual_runs
            SET state = 'failed', finished_at = CURRENT_TIMESTAMP,
                error = 'schema v17 migration invalidated unfinished authorization'
            WHERE state IN ('approved', 'active')
            """
        )
        conn.execute(
            "DELETE FROM settings WHERE key IN ('approved_run_id', 'approved_backup')"
        )
        conn.execute(
            "UPDATE settings SET value = '0', updated_at = CURRENT_TIMESTAMP "
            "WHERE key = 'actual_mutation_enabled'"
        )
        conn.execute("PRAGMA user_version = 17")
        conn.commit()
        version = 17
    if version in (17, 18):
        conn.close()
        raise RuntimeError(
            "schema 17/18 fingerprint payload migration is accepted only by "
            "migrate_fingerprint_payloads.py --run"
        )
    if version == 19:
        conn.close()
        raise RuntimeError(
            "schema 19 quarantine pipeline migration is accepted only by "
            "migrate_quarantine_pipeline.py --run"
        )
    schema_validator(conn, check_integrity=check_integrity)
    return conn



def fingerprint_payload_migration_state(conn: sqlite3.Connection) -> str | None:
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if "settings" not in tables:
        return None
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'fingerprint_payload_migration_gate'"
    ).fetchone()
    return None if row is None else str(row[0])


QUARANTINE_PIPELINE_MIGRATION_GATE = "quarantine_pipeline_migration_gate"


def quarantine_pipeline_migration_state(conn: sqlite3.Connection) -> str | None:
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if "settings" not in tables:
        return None
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (QUARANTINE_PIPELINE_MIGRATION_GATE,)
    ).fetchone()
    return None if row is None else str(row[0])


def pending_migration_gate(conn: sqlite3.Connection) -> tuple[str, str, str] | None:
    """(gate, value, resume command) of an unfinished state migration, if any."""
    state = fingerprint_payload_migration_state(conn)
    if state is not None:
        return "fingerprint payload", state, "migrate_fingerprint_payloads.py --run"
    state = quarantine_pipeline_migration_state(conn)
    if state is not None:
        return "quarantine pipeline", state, "migrate_quarantine_pipeline.py --run"
    return None


def assert_fingerprint_payload_migration_complete(conn: sqlite3.Connection) -> None:
    """Fail closed while any state migration sits between commit and report."""
    pending = pending_migration_gate(conn)
    if pending is not None:
        name, state, command = pending
        raise RuntimeError(
            f"{name} migration is incomplete "
            f"(gate={state!r}); stop routine writers and resume "
            f"{command}"
        )


def sqlite_file_uri(path, query):
    """SQLite URI for a path; '?', '#' and '%' in names must not cut it."""
    from urllib.parse import quote

    return f"file:{quote(Path(path).as_posix(), safe='/')}?{query}"


def _normalized_sql(sql):
    text = re.sub(r"\s+", " ", sql or "").strip()
    return re.sub(r"\bIF NOT EXISTS\b ", "", text, flags=re.IGNORECASE)


@lru_cache(maxsize=1)
def _canonical_schema():
    """Columns, indexes and trigger bodies of a freshly created schema.

    Derived from SCHEMA_SQL itself so validation cannot drift from the DDL
    as tables gain columns (a hand-written list silently missed schema-20
    tables, ownership columns and the unique pair indexes).
    """
    memory = sqlite3.connect(":memory:")
    try:
        memory.executescript(SCHEMA_SQL)
        tables = {
            row[0]: frozenset(column[1] for column in memory.execute(f"PRAGMA table_info({row[0]})"))
            for row in memory.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        indexes = {
            row[0]: _normalized_sql(row[1]) for row in memory.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
            )
        }
        triggers = {
            row[0]: _normalized_sql(row[1]) for row in memory.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
            )
        }
        uniques, foreign_keys = _table_constraints(memory)
    finally:
        memory.close()
    return tables, indexes, triggers, uniques, foreign_keys


def _table_constraints(conn):
    """Declared UNIQUE/PRIMARY KEY column sets and foreign keys per table.

    Table-level constraints become ``sqlite_autoindex_*`` objects without SQL
    text, so the index comparison alone never saw them.
    """
    uniques, foreign_keys = set(), set()
    for (table,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall():
        for index in conn.execute(f"PRAGMA index_list({table})").fetchall():
            # (seq, name, unique, origin, partial)
            if index[2] and index[3] in ("u", "pk"):
                columns = tuple(
                    row[2] for row in conn.execute(f"PRAGMA index_info({index[1]!r})")
                )
                uniques.add((table, columns))
        for key in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall():
            foreign_keys.add((table, key[2], key[3], key[4]))
    return uniques, foreign_keys


def _quarantine_pipeline_cutoff_problem(conn):
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'quarantine_pipeline_cutoff'"
    ).fetchone()
    if row is None:
        return "settings.quarantine_pipeline_cutoff is missing"
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return "settings.quarantine_pipeline_cutoff is not JSON"
    if not isinstance(value, dict) or not all(
        isinstance(value.get(key), int) and not isinstance(value.get(key), bool) and value[key] >= 0
        for key in ("decision_id", "operation_id")
    ):
        return "settings.quarantine_pipeline_cutoff is malformed"
    return None


def validate_schema(
    conn: sqlite3.Connection,
    *,
    check_integrity: bool = True,
    allow_active_migration_gate: bool = False,
    previous_schema: bool = False,
) -> None:
    """Validate the state DB schema and, by default, its full integrity.

    ``previous_schema`` validates a schema-19 source of the 19 -> 20
    migration: every object except the schema-20 pipeline ones.

    Mutation and recovery callers keep the fail-closed full integrity check.
    Read-only UI previews may skip that expensive scan after validating the
    version, required objects, and columns; the real operation validates again
    with the default before it is allowed to mutate anything.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    expected_version = SCHEMA_VERSION - 1 if previous_schema else SCHEMA_VERSION
    if version != expected_version:
        raise RuntimeError(f"schema version mismatch: expected={expected_version}, actual={version}")
    pipeline_tables = QUARANTINE_PIPELINE_TABLES if previous_schema else frozenset()
    pipeline_indexes = QUARANTINE_PIPELINE_INDEXES if previous_schema else frozenset()
    pipeline_triggers = QUARANTINE_PIPELINE_TRIGGERS if previous_schema else frozenset()
    if not allow_active_migration_gate:
        assert_fingerprint_payload_migration_complete(conn)

    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    tables = {row[0] for row in rows}
    missing = (REQUIRED_TABLES - pipeline_tables) - tables
    if missing:
        raise RuntimeError(f"schema tables missing: {sorted(missing)}")
    required_columns = {
        "operation_groups": {
            "group_id", "run_id", "action", "state", "source_path",
            "dest_path", "item_count", "plan_sha256", "manifest_path",
            "source_manifest_json", "source_dev", "source_ino",
            "source_ctime_ns", "destination_dev", "destination_ino",
            "destination_ctime_ns", "error",
        },
        "operations": {
            "operation_id", "run_id", "action", "source_path", "dest_path",
            "file_id", "expected_fingerprint_id", "parent_operation_id",
            "operation_group_id", "state",
        },
        "work_folders": {
            "folder_id", "work_bucket_id", "canonical_path", "role", "state",
            "operation_group_id", "dev", "ino", "ctime_ns",
        },
        "work_aliases": {
            "alias_id", "alias_kind", "alias_key", "alias_display",
            "work_bucket_id", "preferred_folder_id", "origin", "active",
            "supersedes_alias_id",
        },
        "work_management_events": {
            "event_id", "action", "source_work_id", "target_work_id",
            "plan_sha256", "payload_json", "actor", "supersedes_event_id",
            "active",
        },
        "catalog_platform_stats": {
            "title_key", "platform", "status", "genre", "genre_collected_at",
            "tags_collected_at", "cover_url",
        },
        "catalog_platform_tags": {
            "title_key", "platform", "tag", "position",
        },
        "anchor_payload_objects": {
            "payload_hash", "codec", "front_byte_length",
            "tail_byte_length", "raw_length", "compressed_payload",
            "raw_checksum", "created_at",
        },
        "fingerprint_anchor_refs": {
            "fingerprint_id", "payload_hash", "created_at",
        },
        "fingerprints": {
            "fingerprint_id", "front_anchor", "tail_anchor",
            "anchor_payload_state", "anchor_payload_hash",
        },
    }
    (canonical_tables, canonical_indexes, canonical_triggers,
     canonical_uniques, canonical_foreign_keys) = _canonical_schema()
    for table, columns in canonical_tables.items():
        if table in pipeline_tables:
            continue
        if table not in tables:
            raise RuntimeError(f"schema tables missing: {[table]}")
        required_columns[table] = set(required_columns.get(table, set())) | set(columns)
    for table, expected in required_columns.items():
        actual = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        missing_columns = expected - actual
        if missing_columns:
            raise RuntimeError(
                f"schema columns missing from {table}: {sorted(missing_columns)}"
            )
    actual_uniques, actual_foreign_keys = _table_constraints(conn)
    missing_uniques = sorted(
        item for item in canonical_uniques - actual_uniques if item[0] not in pipeline_tables
    )
    if missing_uniques:
        raise RuntimeError(f"schema unique constraints missing: {missing_uniques}")
    missing_foreign_keys = sorted(
        item for item in canonical_foreign_keys - actual_foreign_keys if item[0] not in pipeline_tables
    )
    if missing_foreign_keys:
        raise RuntimeError(f"schema foreign keys missing: {missing_foreign_keys}")
    indexes = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        )
    }
    required_indexes = {
        "operation_groups_run_state",
        "work_folders_work_state",
        "work_folders_one_primary",
        "work_aliases_one_active_key",
        "work_aliases_work_active",
        "work_management_events_work",
        "operations_group_state",
        "catalog_platform_tags_tag",
        "fingerprint_anchor_refs_payload_hash",
        *QUARANTINE_PIPELINE_INDEXES,
        *canonical_indexes,
    }
    missing_indexes = (required_indexes - pipeline_indexes) - indexes
    if missing_indexes:
        raise RuntimeError(f"schema indexes missing: {sorted(missing_indexes)}")
    views = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'view'"
        )
    }
    missing_views = REQUIRED_VIEWS - views
    if missing_views:
        raise RuntimeError(f"schema views missing: {sorted(missing_views)}")

    triggers = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        )
    }
    required_triggers = {
        "fingerprints_no_update",
        "fingerprints_no_delete",
        "anchor_payload_objects_no_update",
        "anchor_payload_objects_no_delete",
        "fingerprint_anchor_refs_no_update",
        "fingerprint_anchor_refs_no_delete",
        "fingerprints_insert_storage_guard",
        "fingerprint_anchor_refs_expected_hash",
        *QUARANTINE_PIPELINE_TRIGGERS,
    }
    required_triggers |= set(canonical_triggers)
    missing_triggers = (required_triggers - pipeline_triggers) - triggers
    if missing_triggers:
        raise RuntimeError(f"schema triggers missing: {sorted(missing_triggers)}")
    # Same names are not enough: an old guard body (e.g. a schema-19
    # fingerprint guard without the pipeline gate) must not pass as 20.
    stored = {
        row[0]: _normalized_sql(row[1]) for row in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type IN ('trigger', 'index') AND sql IS NOT NULL"
        )
    }
    version_bound = {"fingerprints_insert_storage_guard"}
    for name, sql in (*canonical_triggers.items(), *canonical_indexes.items()):
        if name in pipeline_triggers or name in pipeline_indexes:
            continue
        if previous_schema and name in version_bound:
            continue
        if stored.get(name) != sql:
            raise RuntimeError(f"schema object definition differs from this build: {name}")
    if not previous_schema:
        problem = _quarantine_pipeline_cutoff_problem(conn)
        if problem:
            raise RuntimeError(problem)

    analysis_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(file_analysis)")
    }
    if "title_override_json" not in analysis_columns:
        raise RuntimeError("file_analysis.title_override_json is missing")
    for table in ("works", "variants"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "status" not in columns:
            raise RuntimeError(f"{table}.status is missing")

    if check_integrity:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"integrity_check failed: {integrity}")
        foreign_keys = conn.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_keys:
            raise RuntimeError(f"foreign_key_check failed: {foreign_keys[0]}")
        validate_anchor_payload_storage(conn, verify_payloads=True)



@contextmanager
def transaction(conn: sqlite3.Connection, *, immediate: bool = True):
    if conn.in_transaction:
        raise RuntimeError("nested decision_store transactions are not supported")
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        assert_fingerprint_payload_migration_complete(conn)
        yield conn
    except BaseException:
        # KeyboardInterrupt/SystemExit (SIGINT, SIGTERM handler) must not
        # leave a half-written BEGIN IMMEDIATE open on a shared connection.
        conn.rollback()
        raise
    else:
        try:
            conn.commit()
        except BaseException:
            # Deferred foreign keys are checked at commit time.  A failed
            # commit otherwise leaves the invalid transaction open.
            conn.rollback()
            raise



def canonicalize_path(path: os.PathLike | str) -> str:
    return unicodedata.normalize("NFC", os.path.abspath(os.fspath(path)))



def retired_canonical_path(
    conn: sqlite3.Connection,
    file_id: str,
    original_path: os.PathLike | str,
) -> str:
    """Return a stable virtual slot for one retired file identity.

    Title correction deliberately creates a fresh intake identity.  The old
    inactive row must therefore release its former real path, or a markup-only
    correction that materializes back to the same filename violates the UNIQUE
    ``files.canonical_path`` constraint.  Operations and immutable fingerprints
    retain the original path as provenance; this slot is never a real file.
    """
    db_row = conn.execute("PRAGMA database_list").fetchone()
    if db_row is None or not db_row[2]:
        raise RuntimeError("retired canonical path requires a file-backed state DB")
    state_dir = Path(db_row[2]).resolve().parent
    original_name = Path(os.fspath(original_path)).name or "retired-file"
    return canonicalize_path(
        state_dir / "retired_paths" / str(file_id) / original_name
    )



def retire_legacy_title_requeue_path_owners(
    conn: sqlite3.Connection,
    *,
    canonical_path: os.PathLike | str | None = None,
) -> list[dict]:
    """Release real paths held by proven inactive title-requeue tombstones.

    Early title cleanup operations consumed the house source and left its file
    row inactive, but did not move ``canonical_path`` to the virtual retired
    namespace.  Only a committed title-requeue operation whose recorded source
    is still the inactive row's path proves that the row intentionally released
    that path.  Unknown inactive owners remain fail-closed.

    The caller owns the transaction.  Operations and immutable fingerprints
    retain the original real path as provenance.
    """
    target = canonicalize_path(canonical_path) if canonical_path is not None else None
    params: list[object] = []
    target_clause = ""
    if target is not None:
        target_clause = "AND f.canonical_path = ?"
        params.append(target)
    rows = conn.execute(
        f"""
        SELECT DISTINCT f.file_id, f.canonical_path
        FROM files AS f
        WHERE f.active = 0
          AND f.source = 'house'
          {target_clause}
          AND EXISTS (
              SELECT 1
              FROM operations AS requeue
              WHERE requeue.file_id = f.file_id
                AND requeue.action IN ('title_cleanup_requeue', 'user_title_requeue')
                AND requeue.state = 'committed'
                AND requeue.source_path = f.canonical_path
          )
        ORDER BY f.file_id
        """,
        params,
    ).fetchall()
    retired = []
    for row in rows:
        retired_path = retired_canonical_path(
            conn, row["file_id"], row["canonical_path"]
        )
        updated = conn.execute(
            """
            UPDATE files
            SET canonical_path = ?, protected = 0,
                last_seen_at = CURRENT_TIMESTAMP
            WHERE file_id = ? AND canonical_path = ? AND active = 0
              AND source = 'house'
            """,
            (retired_path, row["file_id"], row["canonical_path"]),
        ).rowcount
        if updated:
            retired.append({
                "file_id": row["file_id"],
                "original_path": row["canonical_path"],
                "retired_path": retired_path,
            })
    return retired



def canonicalize_real_path(path: os.PathLike | str) -> str:
    return unicodedata.normalize(
        "NFC", os.path.realpath(os.path.abspath(os.fspath(path)))
    )
