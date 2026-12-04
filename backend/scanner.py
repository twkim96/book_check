import json
import hashlib
import os
import shutil
import sys
import tempfile
import time
import uuid
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

from normalizer import (
    analyze_name_shared,
    has_pass_marker,
    is_supported_file,
    normalize_nfc,
    read_disambig_marker,
    should_exclude_dir,
    should_exclude_file,
    NORMALIZER_VERSION,
)
from project_paths import FILE_INDEX, FILE_LIST, HOUSE_DIR, STATE_DB

DEFAULT_STATE_DB = str(STATE_DB)
INDEX_GENERATION_FILENAME = "index_generation.json"
INDEX_GENERATION_SCHEMA = 1
VERIFIED_HOUSE_INVENTORY_SCHEMA = 1
_VERIFIED_HOUSE_INVENTORY_SECRET = object()

_VerifiedHouseFile = namedtuple("_VerifiedHouseFile", (
    "source", "name", "rel_path", "path", "size", "mtime_ns",
    "dev", "ino", "ctime_ns", "recorded_size", "ext", "core_title",
    "author", "max_number", "effective_max", "unit", "volume_number",
    "start_number", "end_number", "span_ambiguous", "is_side_story",
    "disambig", "complete", "pass_recheck", "title_override",
))


class _VerifiedHouseInventory:
    __slots__ = (
        "schema_version", "normalizer_version", "inventory_revision",
        "house_root", "entries", "_secret",
    )

    def __init__(self, inventory_revision, house_root, entries):
        object.__setattr__(self, "schema_version", VERIFIED_HOUSE_INVENTORY_SCHEMA)
        object.__setattr__(self, "normalizer_version", NORMALIZER_VERSION)
        object.__setattr__(self, "inventory_revision", inventory_revision)
        object.__setattr__(self, "house_root", house_root)
        object.__setattr__(self, "entries", tuple(entries))
        object.__setattr__(self, "_secret", _VERIFIED_HOUSE_INVENTORY_SECRET)

    def __setattr__(self, _name, _value):
        raise AttributeError("verified house inventory is immutable")


def verified_house_inventory_records(inventory, house_root):
    """Validate Scanner provenance and return immutable run-local records."""
    root = str(Path(house_root).expanduser().resolve())
    if (
        not isinstance(inventory, _VerifiedHouseInventory)
        or inventory._secret is not _VERIFIED_HOUSE_INVENTORY_SECRET
        or inventory.schema_version != VERIFIED_HOUSE_INVENTORY_SCHEMA
        or inventory.normalizer_version != NORMALIZER_VERSION
        or inventory.house_root != root
        or not isinstance(inventory.inventory_revision, str)
        or len(inventory.inventory_revision) != 64
    ):
        raise ValueError("verified house inventory contract mismatch")
    return inventory.entries

# ==========================================
# [설정] 소설 파일들이 있는 폴더 경로들을 리스트로 입력하세요.
TARGET_DIRECTORIES = [
    str(HOUSE_DIR)
]
# ==========================================


def _default_index_path(output_path):
    return os.path.join(os.path.dirname(output_path), "file_index.json")


def _backup_before_normalizer_reanalysis(conn, state_db_path):
    stale = conn.execute(
        """
        SELECT COUNT(*)
        FROM file_analysis AS fa
        JOIN files AS f ON f.file_id = fa.file_id
        WHERE fa.normalizer_version != ?
          AND f.active = 1
          AND f.source = 'house'
        """,
        (NORMALIZER_VERSION,),
    ).fetchone()[0]
    if not stale:
        return None
    from decision_store import backup_state_db

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = (
        Path(state_db_path).resolve().parent
        / "backups"
        / f"before_normalizer_rekey_{stamp}_{uuid.uuid4().hex[:8]}.sqlite3"
    )
    backup = backup_state_db(conn, backup_path)
    print(f"  💾 정규화 재분석 전 DB 백업: {backup}")
    return backup


def _build_entry(
    path, base_dir, entry_type, decision_projection=None, analysis=None,
    verified_size=None,
):
    name = normalize_nfc(os.path.basename(path))
    rel_path = normalize_nfc(os.path.relpath(path, base_dir))
    info = analysis or analyze_name_shared(name)
    volume_number = info.get("volume_number")
    entry = {
        "type": entry_type,
        "name": name,
        "rel_path": rel_path,
        "ext": info["ext"],
        "size": None,
        "core_title": info["core_title"],
        "author": info["author"],
        "max_number": info["max_number"],
        "effective_max": info["effective_max"],
        "unit": info["unit"],
        "volume_number": list(volume_number) if volume_number is not None else None,
        "start_number": info["start_number"],
        "end_number": info["end_number"],
        "span_ambiguous": info["span_ambiguous"],
        "disambig": info["disambig"],
        "complete": info["complete"],
        "title_override": bool(info.get("title_override")),
    }

    if entry_type == "file":
        if verified_size is not None:
            entry["size"] = verified_size
        else:
            try:
                entry["size"] = os.path.getsize(path)
            except OSError:
                entry["size"] = None

        legacy_marker = has_pass_marker(name) or read_disambig_marker(name) > 1
        projection = (decision_projection or {}).get(os.path.abspath(path))
        if projection is None and decision_projection:
            from decision_store import canonicalize_path

            projection = decision_projection.get(canonicalize_path(path))
        if projection:
            assignment_state = projection["assignment_state"]
            entry.update({
                "file_id": projection["file_id"],
                "work_bucket_id": projection["work_bucket_id"],
                "variant_id": projection["variant_id"],
                "assignment_state": assignment_state,
                "protected": bool(projection["protected"]),
                "representative": bool(projection["representative"]),
                "legacy_marker": legacy_marker,
                "legacy_unresolved": assignment_state == "legacy_unresolved",
            })
        else:
            assignment_state = "legacy_unresolved" if legacy_marker else "unassigned"
            entry.update({
                "file_id": None,
                "work_bucket_id": None,
                "variant_id": None,
                "assignment_state": assignment_state,
                "protected": False,
                "representative": False,
                "legacy_marker": legacy_marker,
                "legacy_unresolved": legacy_marker,
            })

    return entry


class IndexSnapshotStale(RuntimeError):
    """The DB/index snapshot cannot prove the current house inventory."""


def _atomic_json_write(path, payload):
    """Replace one JSON surface atomically without exposing a partial index."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            # One write of the encoded text: json.dump with indent hands
            # the file ~2M small chunks (the 20k-entry index took ~1.3s).
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_copy_replace(source, destination):
    destination = Path(destination)
    source = Path(source)
    source_sha256 = _sha256_file(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise RuntimeError(f"index destination is a symlink: {destination}")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb", dir=destination.parent, prefix=f".{destination.name}.",
            suffix=".tmp", delete=False,
        ) as output, open(source, "rb") as input_file:
            temporary = Path(output.name)
            shutil.copyfileobj(input_file, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
        temporary = None
        if _sha256_file(destination) != source_sha256:
            raise RuntimeError(f"published index SHA-256 mismatch: {destination}")
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def _publish_generation_transaction(staged_destinations):
    """Publish several files and restore the previous generation on failure."""
    backups = {}
    published = []
    preserve_backups = False
    try:
        for destination, _source in staged_destinations:
            destination = Path(destination)
            if destination.is_symlink():
                raise RuntimeError(f"index destination is a symlink: {destination}")
            if destination.exists():
                backup = destination.parent / (
                    f".{destination.name}.generation-backup-{uuid.uuid4().hex}"
                )
                _atomic_copy_replace(destination, backup)
                backups[destination] = backup
            else:
                backups[destination] = None
        for destination, source in staged_destinations:
            _atomic_copy_replace(source, destination)
            published.append(Path(destination))
    except BaseException:
        restore_errors = []
        for destination, backup in backups.items():
            try:
                if backup is None:
                    if destination.exists() and not destination.is_symlink():
                        destination.unlink()
                else:
                    _atomic_copy_replace(backup, destination)
            except Exception as exc:  # preserve the original publish failure
                restore_errors.append(f"{destination}: {exc}")
        if restore_errors:
            preserve_backups = True
            raise RuntimeError(
                "index generation publish failed and rollback was incomplete: "
                + "; ".join(restore_errors)
                + "; backups="
                + ",".join(str(path) for path in backups.values() if path is not None)
            )
        raise
    finally:
        if not preserve_backups:
            for backup in backups.values():
                if backup is not None:
                    try:
                        backup.unlink()
                    except FileNotFoundError:
                        pass


def _generation_manifest_path(index_path):
    return Path(index_path).parent / INDEX_GENERATION_FILENAME


def _index_coordinates(row, start_number, end_number):
    """The one index projection of a file's canonical DB coordinate.

    Shared by the full scan and the verified DB snapshot so both write the
    same ``volume_number`` (a JSON list) for every coordinate kind.
    """
    kind = row["coordinate_kind"]

    def rational(num, den):
        if num is None:
            return None
        return num if int(den or 1) == 1 else num / den

    if kind == "volume" and row["volume_num"] is not None:
        volume = rational(row["volume_num"], row["volume_den"])
        return [rational(row["part_num"], row["part_den"]), volume], volume, volume
    if kind == "part" and row["part_num"] is not None:
        return [rational(row["part_num"], row["part_den"]), None], start_number, end_number
    if kind == "episode":
        return None, row["episode_start"], row["episode_end"]
    return None, start_number, end_number


def validate_index_generation(index_path, file_list_path=None):
    """Validate an optional 1.3.7 generation manifest fail-closed when present."""
    index_path = Path(index_path)
    manifest_path = _generation_manifest_path(index_path)
    if manifest_path.is_symlink():
        raise IndexSnapshotStale("index generation manifest is a symlink")
    if not manifest_path.exists():
        return None
    if file_list_path is None:
        file_list_path = index_path.parent / "file_list.json"
    file_list_path = Path(file_list_path)
    for surface in (index_path, file_list_path):
        # A symlinked surface would let the hash check read a file the
        # generation never wrote.
        if surface.is_symlink():
            raise IndexSnapshotStale(f"index surface is a symlink: {surface.name}")
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    if manifest.get("schema_version") != INDEX_GENERATION_SCHEMA:
        raise IndexSnapshotStale("unsupported index generation manifest")
    if manifest.get("normalizer_version") != NORMALIZER_VERSION:
        raise IndexSnapshotStale("index generation normalizer version changed")
    surfaces = manifest.get("surfaces") or {}
    expected_index = surfaces.get("file_index") or {}
    if _sha256_file(index_path) != expected_index.get("sha256"):
        raise IndexSnapshotStale("file_index.json generation hash mismatch")
    expected_list = surfaces.get("file_list") or {}
    if not file_list_path.exists() or _sha256_file(file_list_path) != expected_list.get("sha256"):
        raise IndexSnapshotStale("file_list.json generation hash mismatch")
    with open(index_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if payload.get("generation_id") != manifest.get("generation_id"):
        raise IndexSnapshotStale("index generation id mismatch")
    return manifest


def _prune_generation_staging(parent, *, keep=3):
    root = Path(parent) / ".index_generations"
    if not root.is_dir():
        return
    generations = sorted(
        (path for path in root.iterdir() if path.is_dir() and not path.is_symlink()),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    for stale in generations[keep:]:
        shutil.rmtree(stale)


def _write_index_surfaces(
    entries,
    output_path,
    index_output_path,
    *,
    index_mode="full_scan",
    inventory_revision=None,
):
    generation_started_at = time.perf_counter()
    files = sorted({entry["name"] for entry in entries})
    generation_id = uuid.uuid4().hex
    generated_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    payload = {
        "version": 2,
        "normalizer_version": NORMALIZER_VERSION,
        "generation_id": generation_id,
        "generated_at": generated_at,
        "entries": entries,
    }
    if index_mode:
        payload["index_mode"] = index_mode
    if inventory_revision:
        payload["inventory_revision"] = inventory_revision
    output_path = Path(output_path)
    index_output_path = Path(index_output_path)
    if output_path.parent.resolve() != index_output_path.parent.resolve():
        raise RuntimeError("index generation surfaces must share one publication directory")
    staging_dir = output_path.parent / ".index_generations" / generation_id
    staging_dir.mkdir(parents=True, exist_ok=False)
    staged_list = staging_dir / output_path.name
    staged_index = staging_dir / index_output_path.name
    staged_manifest = staging_dir / INDEX_GENERATION_FILENAME
    _atomic_json_write(staged_list, files)
    _atomic_json_write(staged_index, payload)
    with open(staged_list, "r", encoding="utf-8") as handle:
        staged_files = json.load(handle)
    with open(staged_index, "r", encoding="utf-8") as handle:
        staged_payload = json.load(handle)
    if not isinstance(staged_files, list):
        raise RuntimeError("staged file_list.json is not an array")
    if (
        staged_payload.get("version") != 2
        or staged_payload.get("generation_id") != generation_id
        or not isinstance(staged_payload.get("entries"), list)
    ):
        raise RuntimeError("staged file_index.json generation validation failed")
    staged_file_count = sum(
        entry.get("type") == "file" for entry in staged_payload["entries"]
    )
    if staged_file_count != sum(entry["type"] == "file" for entry in entries):
        raise RuntimeError("staged file_index.json file count mismatch")
    manifest = {
        "schema_version": INDEX_GENERATION_SCHEMA,
        "generation_id": generation_id,
        "inventory_revision": inventory_revision,
        "normalizer_version": NORMALIZER_VERSION,
        "file_count": staged_file_count,
        "entry_count": len(entries),
        "generated_at": generated_at,
        "surfaces": {
            "file_list": {
                "name": output_path.name,
                "sha256": _sha256_file(staged_list),
            },
            "file_index": {
                "name": index_output_path.name,
                "sha256": _sha256_file(staged_index),
            },
        },
    }
    _atomic_json_write(staged_manifest, manifest)
    manifest_path = output_path.parent / INDEX_GENERATION_FILENAME
    _publish_generation_transaction([
        (output_path, staged_list),
        (index_output_path, staged_index),
        (manifest_path, staged_manifest),
    ])
    validate_index_generation(index_output_path, output_path)
    _prune_generation_staging(output_path.parent)
    generation_seconds = round(time.perf_counter() - generation_started_at, 6)
    return {
        "ok": True,
        "index_mode": index_mode,
        "file_name_count": len(files),
        "file_entry_count": sum(entry["type"] == "file" for entry in entries),
        "entry_count": len(entries),
        "inventory_revision": inventory_revision,
        "generation_id": generation_id,
        "generation_manifest": str(manifest_path),
        "generation_seconds": generation_seconds,
        "surface_bytes": staged_list.stat().st_size + staged_index.stat().st_size,
        "surface_hash_count": 2,
    }


def _strict_identity_matches(row, stat_result):
    return bool(
        row["size"] == stat_result.st_size
        and row["mtime_ns"] == stat_result.st_mtime_ns
        and (row["dev"] is None or row["dev"] == stat_result.st_dev)
        and (row["ino"] is None or row["ino"] == stat_result.st_ino)
    )


def _analysis_identity_matches(row, name, stat_result):
    return bool(
        row["analysis_normalizer_version"] == NORMALIZER_VERSION
        and row["analyzed_name"] == name
        and row["analyzed_size"] == stat_result.st_size
        and row["analyzed_mtime_ns"] == stat_result.st_mtime_ns
    )


def _state_projection_rows(conn):
    return conn.execute(
        """
        SELECT f.file_id, f.canonical_path, f.size, f.mtime_ns,
               f.dev, f.ino, f.ctime_ns, f.variant_id,
               f.assignment_state, f.protected,
               f.coordinate_kind, f.part_num, f.part_den,
               f.volume_num, f.volume_den,
               f.episode_start, f.episode_end,
               f.span_ambiguous,
               v.work_bucket_id,
               CASE WHEN r.file_id IS NULL THEN 0 ELSE 1 END AS representative,
               a.normalizer_version AS analysis_normalizer_version,
               a.analyzed_name, a.core_title, a.author,
               a.max_number, a.effective_max, a.unit, a.complete, a.disambig,
               a.analyzed_size, a.analyzed_mtime_ns, a.analyzed_ctime_ns,
               a.title_override_json
        FROM files AS f
        LEFT JOIN variants AS v ON v.variant_id = f.variant_id
        LEFT JOIN representatives AS r ON r.file_id = f.file_id
        LEFT JOIN file_analysis AS a ON a.file_id = f.file_id
        WHERE f.active = 1 AND f.source = 'house'
        ORDER BY f.canonical_path
        """
    ).fetchall()


# A backup or sync client watching the house (Google Drive's local-folder
# backup, for one) briefly holds a second hard link to a file it is uploading.
# Files this run just published are the ones it is busy with, so the index
# Doctor waits this long for those links to drop before giving up the
# snapshot projection for the full Scanner fallback.
TRANSIENT_LINK_WAIT_SECONDS = 60.0
TRANSIENT_LINK_POLL_SECONDS = 1.0


def _run_published_extra_link_paths(conn, issues, run_id):
    """Paths whose only Doctor issue is an extra link on this run's output.

    Returns None unless every issue is ``unsafe_file_link`` on a regular file
    we own that an operation of ``run_id`` published at that exact path.  Any
    other issue, an older file or a foreign owner keeps the fail-closed path.
    """
    if not run_id or not issues:
        return None
    paths = []
    for issue in issues:
        if issue.get("kind") != "unsafe_file_link":
            return None
        path = issue.get("path")
        published = conn.execute(
            """
            SELECT 1 FROM operations
            WHERE run_id = ? AND file_id = ? AND dest_path = ?
            LIMIT 1
            """,
            (run_id, issue.get("file_id"), path),
        ).fetchone()
        if published is None:
            return None
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            return None
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            return None
        paths.append(path)
    return paths


def _wait_for_single_links(
    paths,
    *,
    timeout=None,
    poll=None,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Poll until every path has exactly one link, or the timeout passes."""
    timeout = TRANSIENT_LINK_WAIT_SECONDS if timeout is None else timeout
    poll = TRANSIENT_LINK_POLL_SECONDS if poll is None else poll
    deadline = clock() + timeout
    while True:
        pending = []
        for path in paths:
            try:
                links = os.stat(path, follow_symlinks=False).st_nlink
            except OSError:
                return False
            if links != 1:
                pending.append(path)
        if not pending:
            return True
        if clock() >= deadline:
            return False
        paths = pending
        sleep(poll)


def _build_verified_index_snapshot_from_state_db(
    house_dir,
    state_db_path,
    *,
    allowed_active_run_id=None,
    verify_doctor=True,
    issue_integrity_receipt=False,
):
    """Project the current index from journaled DB rows after a cheap path walk.

    The walk proves that no supported file was added or removed outside the
    program.  File identity and stored analysis must match exactly.  Any gap is
    fail-closed so the caller can fall back to the complete Scanner reconcile.
    """
    import decision_store

    house_root = Path(house_dir).expanduser().resolve()
    if not house_root.is_dir():
        raise IndexSnapshotStale(f"house root is missing: {house_root}")

    conn = decision_store.connect_state_db_readonly(state_db_path)
    integrity_receipt = None
    try:
        if verify_doctor:
            if issue_integrity_receipt:
                # Opening the first schema page can materialize SQLite's empty
                # WAL sidecar even on a read-only connection. Prime that
                # benign storage state before binding the Doctor receipt.
                conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
                # Capture the storage identity that Doctor is about to check.
                # A writer committing anywhere during Doctor must invalidate
                # this receipt rather than being stamped as newly validated.
                integrity_receipt = decision_store.issue_state_integrity_receipt(
                    state_db_path, run_id=allowed_active_run_id
                )
            issues = decision_store.doctor_issues(
                conn, allowed_active_run_id=allowed_active_run_id
            )
            linked = _run_published_extra_link_paths(
                conn, issues, allowed_active_run_id
            )
            if linked and _wait_for_single_links(linked):
                # Only the link count was outside the contract, so run the
                # complete Doctor again instead of trusting the wait.
                issues = decision_store.doctor_issues(
                    conn, allowed_active_run_id=allowed_active_run_id
                )
            if issues:
                raise IndexSnapshotStale(
                    f"doctor issues: {len(issues)} ({issues[0]['kind']})"
                )
            if issue_integrity_receipt and not (
                decision_store.state_integrity_receipt_is_current(
                    integrity_receipt,
                    state_db_path,
                    run_id=allowed_active_run_id,
                )
            ):
                raise IndexSnapshotStale("state DB changed during final Doctor")
        rows = _state_projection_rows(conn)
    finally:
        conn.close()

    rows_by_path = {row["canonical_path"]: row for row in rows}
    expected_paths = set()
    for row in rows:
        path = Path(row["canonical_path"])
        try:
            relative = path.relative_to(house_root)
        except ValueError as exc:
            raise IndexSnapshotStale(
                f"active house row is outside the configured root: {path}"
            ) from exc
        if (
            any(should_exclude_dir(part) for part in relative.parts[:-1])
            or should_exclude_file(relative.name)
            or not is_supported_file(relative.name)
        ):
            continue
        expected_paths.add(normalize_nfc(str(relative)))

    entries = []
    auditor_inventory = []
    seen_paths = set()
    revision_rows = []
    base_dir = str(house_root)
    for root, dirs, files in os.walk(house_root, followlinks=False):
        dirs[:] = [directory for directory in dirs if not should_exclude_dir(directory)]
        for filename in files:
            if should_exclude_file(filename) or not is_supported_file(filename):
                continue
            path = Path(root) / filename
            canonical_path = decision_store.canonicalize_path(path)
            row = rows_by_path.get(canonical_path)
            if row is None:
                raise IndexSnapshotStale(
                    f"supported house file is absent from state DB: {path}"
                )
            try:
                stat_result = os.stat(path, follow_symlinks=False)
            except OSError as exc:
                raise IndexSnapshotStale(f"house file cannot be statted: {path}") from exc
            if not _strict_identity_matches(row, stat_result):
                raise IndexSnapshotStale(f"house file identity changed: {path}")
            normalized_name = normalize_nfc(filename)
            if not _analysis_identity_matches(row, normalized_name, stat_result):
                raise IndexSnapshotStale(f"file analysis is stale: {path}")

            analysis = analyze_name_shared(normalized_name)
            analysis.update({
                "core_title": row["core_title"],
                "author": row["author"],
                "max_number": row["max_number"],
                "effective_max": row["effective_max"],
                "unit": row["unit"],
                "complete": bool(row["complete"]),
                "disambig": row["disambig"],
                "title_override": bool(row["title_override_json"]),
            })
            volume_number, start_number, end_number = _index_coordinates(
                row, analysis.get("start_number"), analysis.get("end_number"),
            )
            analysis.update({
                "volume_number": volume_number,
                "start_number": start_number,
                "end_number": end_number,
                # Same source as the full scan: the DB coordinate's flag.
                "span_ambiguous": bool(row["span_ambiguous"]),
            })
            projection = {
                "file_id": row["file_id"],
                "variant_id": row["variant_id"],
                "assignment_state": row["assignment_state"],
                "protected": row["protected"],
                "work_bucket_id": row["work_bucket_id"],
                "representative": row["representative"],
            }
            relative = normalize_nfc(os.path.relpath(path, house_root))
            entries.append(
                _build_entry(
                    str(path), base_dir, "file",
                    {canonical_path: projection}, analysis=analysis,
                    verified_size=stat_result.st_size,
                )
            )
            volume_number = analysis.get("volume_number")
            auditor_inventory.append(_VerifiedHouseFile(
                source="house",
                name=normalized_name,
                rel_path=relative,
                path=str(path),
                size=stat_result.st_size,
                mtime_ns=stat_result.st_mtime_ns,
                dev=stat_result.st_dev,
                ino=stat_result.st_ino,
                ctime_ns=stat_result.st_ctime_ns,
                recorded_size=row["size"],
                ext=analysis["ext"],
                core_title=analysis["core_title"],
                author=analysis["author"],
                max_number=analysis["max_number"],
                effective_max=analysis["effective_max"],
                unit=analysis["unit"],
                volume_number=(
                    tuple(volume_number) if volume_number is not None else None
                ),
                start_number=analysis.get("start_number"),
                end_number=analysis.get("end_number"),
                span_ambiguous=bool(analysis.get("span_ambiguous", False)),
                is_side_story=bool(analysis.get("is_side_story", False)),
                disambig=analysis.get("disambig", 1),
                complete=bool(analysis["complete"]),
                pass_recheck=(
                    has_pass_marker(normalized_name)
                    or read_disambig_marker(normalized_name) > 1
                ),
                title_override=bool(row["title_override_json"]),
            ))
            seen_paths.add(relative)
            revision_rows.append((
                row["file_id"], relative, stat_result.st_size,
                stat_result.st_mtime_ns, stat_result.st_dev, stat_result.st_ino,
                row["analysis_normalizer_version"], row["core_title"],
                row["variant_id"], row["assignment_state"], row["protected"],
                row["work_bucket_id"], row["representative"],
            ))

        if os.path.abspath(root) != base_dir:
            for directory_name in dirs:
                entries.append(
                    _build_entry(
                        os.path.join(root, directory_name), base_dir, "dir"
                    )
                )

    if seen_paths != expected_paths:
        missing = sorted(expected_paths - seen_paths)[:3]
        extra = sorted(seen_paths - expected_paths)[:3]
        raise IndexSnapshotStale(
            f"house inventory differs from state DB: missing={missing}, extra={extra}"
        )

    entries.sort(key=lambda item: (item["rel_path"], item["name"]))
    auditor_inventory.sort(
        key=lambda item: (item.rel_path, item.name)
    )
    revision = hashlib.sha256(
        json.dumps(
            revision_rows, ensure_ascii=False, sort_keys=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return (
        entries,
        revision,
        _VerifiedHouseInventory(revision, str(house_root), auditor_inventory),
        integrity_receipt,
    )


def build_index_entries_from_state_db(
    house_dir,
    state_db_path,
    *,
    allowed_active_run_id=None,
    verify_doctor=True,
):
    """Return the public projection while keeping run-local evidence private."""
    entries, revision, _auditor_inventory, _integrity_receipt = (
        _build_verified_index_snapshot_from_state_db(
            house_dir,
            state_db_path,
            allowed_active_run_id=allowed_active_run_id,
            verify_doctor=verify_doctor,
        )
    )
    return entries, revision


def validate_index_snapshot(
    house_dir,
    index_path,
    state_db_path,
    *,
    allowed_active_run_id=None,
    verify_doctor=True,
):
    """Return a reusable projected snapshot or a fail-closed fallback reason."""
    try:
        validate_index_generation(index_path)
        with open(index_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if payload.get("version") != 2 or not isinstance(payload.get("entries"), list):
            raise IndexSnapshotStale("index is not a v2 payload")
        if payload.get("normalizer_version") != NORMALIZER_VERSION:
            raise IndexSnapshotStale("normalizer version changed")
        entries, revision, auditor_inventory, _integrity_receipt = (
            _build_verified_index_snapshot_from_state_db(
                house_dir,
                state_db_path,
                allowed_active_run_id=allowed_active_run_id,
                verify_doctor=verify_doctor,
            )
        )
        if payload["entries"] != entries:
            raise IndexSnapshotStale("index entries differ from the verified DB projection")
        return {
            "valid": True,
            "entries": entries,
            "inventory_revision": revision,
            "auditor_inventory": auditor_inventory,
            "reason": None,
        }
    except Exception as exc:
        return {
            "valid": False,
            "entries": None,
            "inventory_revision": None,
            "auditor_inventory": None,
            "reason": str(exc),
        }


def _generate_file_list_from_state_db_unlocked(
    house_dir,
    output_path,
    index_output_path,
    state_db_path,
    *,
    allowed_active_run_id=None,
):
    """Write final public indexes without a second Scanner reconciliation."""
    entries, revision, _auditor_inventory, integrity_receipt = (
        _build_verified_index_snapshot_from_state_db(
            house_dir,
            state_db_path,
            allowed_active_run_id=allowed_active_run_id,
            issue_integrity_receipt=True,
        )
    )
    result = _write_index_surfaces(
        entries,
        output_path,
        index_output_path,
        index_mode="state_db_projection",
        inventory_revision=revision,
    )
    result["_state_integrity_receipt"] = integrity_receipt
    print(
        "\n✅ DB snapshot index 완료: "
        f"파일 {result['file_entry_count']}개, revision={revision[:12]}"
    )
    print(f"👉 {output_path}")
    print(f"👉 {index_output_path}")
    return result


def generate_file_list_from_state_db(
    house_dir,
    output_path,
    index_output_path,
    state_db_path,
    *,
    allowed_active_run_id=None,
    temp_root=None,
):
    """Project and publish while participating in the shared roots lock."""
    from mutation_io import mutation_lock_for_roots
    from project_paths import TEMP_DIR

    with mutation_lock_for_roots(
        house_dir, temp_root or TEMP_DIR, "scanner-state-db-projection"
    ):
        return _generate_file_list_from_state_db_unlocked(
            house_dir,
            output_path,
            index_output_path,
            state_db_path,
            allowed_active_run_id=allowed_active_run_id,
        )


def get_file_entries(
    directory_list,
    progress_interval=1000,
    progress_seconds=5.0,
    state_db_path=None,
):
    directory_list = list(directory_list)
    entries = []
    decision_conn = None
    seen_file_ids = set()
    analysis_rekeys = []
    previous_core_titles = {}
    if state_db_path:
        from decision_store import initialize_state_db

        decision_conn = initialize_state_db(state_db_path)
        _backup_before_normalizer_reanalysis(decision_conn, state_db_path)
        decision_conn.execute("BEGIN IMMEDIATE")
    processed = 0
    last_reported = 0
    last_report_time = time.monotonic()

    try:
        for directory in directory_list:
            print(f"📂 스캔 시작: {directory}")

            if not os.path.exists(directory):
                print(f"⚠️ 경고: 경로를 찾을 수 없습니다 -> {directory}")
                continue

            base_dir = os.path.abspath(directory)

            for root, dirs, files in os.walk(directory):
                dirs[:] = [d for d in dirs if not should_exclude_dir(d)]

                for file in files:
                    processed += 1
                    now = time.monotonic()
                    count_due = progress_interval and processed - last_reported >= progress_interval
                    time_due = progress_seconds and now - last_report_time >= progress_seconds
                    if count_due or time_due:
                        print(f"  ... {processed}개 처리 중")
                        last_reported = processed
                        last_report_time = now
                    if should_exclude_file(file) or not is_supported_file(file):
                        continue
                    path = os.path.join(root, file)
                    if os.path.islink(path):
                        # A symlink is not a library book (it can point
                        # outside the house); Doctor reports managed ones.
                        print(f"  ⚠️ symlink 건너뜀: {path}")
                        continue
                    projection = None
                    analysis = None
                    if decision_conn is not None:
                        from decision_store import (
                            build_file_analysis,
                            canonicalize_path,
                            reconcile_file_metadata,
                        )

                        name = normalize_nfc(file)
                        analysis = build_file_analysis(name)
                        legacy_marker = has_pass_marker(name) or read_disambig_marker(name) > 1
                        previous = decision_conn.execute(
                            """
                            SELECT f.file_id, a.core_title
                            FROM files AS f
                            JOIN file_analysis AS a ON a.file_id = f.file_id
                            WHERE f.canonical_path = ? AND f.active = 1
                            """,
                            (canonicalize_path(path),),
                        ).fetchone()
                        if previous is not None:
                            from decision_store import build_effective_file_analysis

                            previous_core_titles[previous["file_id"]] = previous[
                                "core_title"
                            ]
                            analysis = build_effective_file_analysis(
                                decision_conn, previous["file_id"], name
                            )
                        projection = dict(reconcile_file_metadata(
                            decision_conn,
                            path,
                            source="house",
                            legacy_marker=legacy_marker,
                            analysis=analysis,
                        ))
                        stored_analysis = decision_conn.execute(
                            """
                            SELECT core_title, readable_title, catalog_query_title,
                                   author, max_number, effective_max, unit, complete,
                                   disambig, title_override_json
                            FROM file_analysis WHERE file_id = ?
                            """,
                            (projection["file_id"],),
                        ).fetchone()
                        if stored_analysis is not None:
                            analysis.update({
                                "core_title": stored_analysis["core_title"],
                                "readable_title": stored_analysis["readable_title"],
                                "catalog_query_title": stored_analysis["catalog_query_title"],
                                "author": stored_analysis["author"],
                                "max_number": stored_analysis["max_number"],
                                "effective_max": stored_analysis["effective_max"],
                                "unit": stored_analysis["unit"],
                                "complete": bool(stored_analysis["complete"]),
                                "disambig": stored_analysis["disambig"],
                                "title_override": bool(stored_analysis["title_override_json"]),
                            })
                        seen_file_ids.add(projection["file_id"])
                    if projection:
                        from decision_store import canonicalize_path

                        projection_map = {canonicalize_path(path): projection}
                    else:
                        projection_map = None
                    entries.append(_build_entry(
                        path, base_dir, "file", projection_map, analysis=analysis
                    ))

                # 카테고리 루트 폴더 자체는 제외하고, 그 아래 묶음 폴더만 인덱싱한다.
                if os.path.abspath(root) != base_dir:
                    for directory_name in dirs:
                        entries.append(
                            _build_entry(os.path.join(root, directory_name), base_dir, "dir")
                        )
    except Exception:
        if decision_conn is not None:
            decision_conn.rollback()
        raise
    else:
        if decision_conn is not None:
            from decision_store import (
                migrate_catalog_title_keys,
                prune_file_analysis_projection,
                sync_contextual_bare_volume_metadata,
            )

            prune_file_analysis_projection(
                decision_conn,
                seen_file_ids=seen_file_ids,
                scanned_roots=directory_list,
            )
            sync_contextual_bare_volume_metadata(
                decision_conn,
                target_sources=("house",),
                evidence_sources=("house",),
                managed_core_hints=previous_core_titles,
                eligible_file_ids=seen_file_ids,
            )

            # The first pass above records stable identities. Refresh only the
            # in-memory index metadata from the now context-complete DB; no
            # second filesystem walk or body read is needed.
            refreshed = {
                row["file_id"]: row
                for row in decision_conn.execute(
                    """
                    SELECT f.file_id, f.coordinate_kind, f.part_num, f.part_den,
                           f.volume_num, f.volume_den, f.episode_start, f.episode_end,
                           f.span_ambiguous,
                           a.core_title, a.author, a.max_number, a.effective_max,
                           a.unit, a.complete, a.disambig, a.title_override_json
                    FROM files AS f
                    JOIN file_analysis AS a ON a.file_id = f.file_id
                    WHERE f.active = 1 AND f.source = 'house'
                    """
                )
            }
            for entry in entries:
                if entry.get("type") != "file" or not entry.get("file_id"):
                    continue
                row = refreshed.get(entry["file_id"])
                if row is None:
                    continue
                previous_core = previous_core_titles.get(entry["file_id"])
                if (
                    previous_core
                    and row["core_title"]
                    and previous_core != row["core_title"]
                ):
                    # Compare the pre-scan semantic key directly with the
                    # final contextual key.  Recording the transient raw-name
                    # key would create A->B->A chains on every warm rescan.
                    analysis_rekeys.append((previous_core, row["core_title"]))
                volume_number, start_number, end_number = _index_coordinates(
                    row, entry.get("start_number"), entry.get("end_number"),
                )
                entry.update({
                    "core_title": row["core_title"],
                    "author": row["author"],
                    "max_number": row["max_number"],
                    "effective_max": row["effective_max"],
                    "unit": row["unit"],
                    "volume_number": volume_number,
                    "start_number": start_number,
                    "end_number": end_number,
                    "span_ambiguous": bool(row["span_ambiguous"]),
                    "disambig": row["disambig"],
                    "complete": bool(row["complete"]),
                    "title_override": bool(row["title_override_json"]),
                })
            rekey_result = migrate_catalog_title_keys(decision_conn, analysis_rekeys)
            if rekey_result["migrated"]:
                print(
                    "  🔑 정규화 제목 키 이전: "
                    f"{rekey_result['migrated']}개, "
                    f"성공 메타데이터 보존 {rekey_result['successful_rows_preserved']}건, "
                    f"실패 결과 폐기 {rekey_result['failed_rows_discarded']}건"
                )
            decision_conn.commit()
    finally:
        if decision_conn is not None:
            decision_conn.close()

    return sorted(entries, key=lambda item: (item["rel_path"], item["name"]))


def get_file_list(directory_list, state_db_path=None):
    entries = get_file_entries(directory_list, state_db_path=state_db_path)
    return sorted({entry["name"] for entry in entries})


def _generate_file_list_unlocked(
    directory_list,
    output_path,
    index_output_path=None,
    state_db_path=None,
):
    """지정된 디렉토리들을 스캔하여 레거시 목록과 구조화 인덱스를 저장합니다."""
    entries = get_file_entries(directory_list, state_db_path=state_db_path)
    index_output_path = index_output_path or _default_index_path(output_path)

    try:
        if not entries:
            print("\nℹ️ 스캔된 파일이 없습니다. 빈 인덱스를 저장합니다.")
        result = _write_index_surfaces(
            entries,
            output_path,
            index_output_path,
            index_mode="full_scan",
        )
        print(
            f"\n✅ 스캔 완료! 총 {result['file_name_count']}개의 파일 목록을 "
            "다음 위치에 저장했습니다:"
        )
        print(f"👉 {output_path}")
        print(f"👉 {index_output_path}")
        return True
    except PermissionError:
        print(f"\n❌ 오류: '{output_path}' 또는 '{index_output_path}' 경로에 파일을 저장할 권한이 없습니다.")
        return False
    except Exception as e:
        print(f"\n❌ 오류 발생: {e}")
        return False


def generate_file_list(
    directory_list,
    output_path,
    index_output_path=None,
    state_db_path=None,
    *,
    temp_root=None,
):
    """Scan and publish while participating in the shared roots lock."""
    from mutation_io import mutation_lock_for_roots
    from project_paths import TEMP_DIR

    directory_list = list(directory_list)
    if not directory_list:
        raise ValueError("at least one scanner directory is required")
    with mutation_lock_for_roots(
        directory_list[0], temp_root or TEMP_DIR, "scanner-full-scan"
    ):
        return _generate_file_list_unlocked(
            directory_list,
            output_path,
            index_output_path,
            state_db_path,
        )


if __name__ == "__main__":
    default_output_path = str(FILE_LIST)
    default_index_path = str(FILE_INDEX)

    ok = generate_file_list(
        TARGET_DIRECTORIES,
        default_output_path,
        default_index_path,
        state_db_path=DEFAULT_STATE_DB,
    )
    if not ok:
        print("❌ index 생성 또는 검증에 실패했습니다.", file=sys.stderr)
        sys.exit(1)
    print("이제 크롬 확장에서 file_list.json을 선택하여 업로드하세요.")
