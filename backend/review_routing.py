"""Durable AI opinions on review rows; never create human decisions."""
from __future__ import annotations

import json
import os
from stat import S_ISREG
import re
from collections.abc import Mapping

import decision_store

_SHA = re.compile(r"^[0-9a-f]{64}$")
_ROUTES = {"human", "preserve", "ai_followup", "resolved"}


def _valid_evidence(path, sha256):
    from mutation_io import inspect_open_regular_file_fd, opened_regular_file_nofollow
    try:
        with opened_regular_file_nofollow(path, flags=os.O_RDONLY | os.O_NONBLOCK) as fd:
            return inspect_open_regular_file_fd(fd).sha256 == sha256
    except (OSError, ValueError, RuntimeError):
        return False


MAX_MOVE_HOPS = 8


def _moved_since_fingerprint(conn, file_id, recorded, identity, raw_sha256):
    """Committed moves of these exact bytes lead from the fingerprint's
    location to the file's current one (an intake, relocation or volume move
    leaves the fingerprint where the bytes were read: it is immutable)."""
    path, _dev, ino, size, mtime = recorded
    for _ in range(MAX_MOVE_HOPS):
        step = conn.execute(
            """SELECT dest_path, destination_ino, destination_size, destination_mtime_ns FROM operations
            WHERE file_id=? AND state='committed' AND dest_path IS NOT NULL
              AND source_path=? AND source_ino=? AND expected_size=? AND expected_mtime_ns=?
              AND source_sha256=? AND destination_sha256=?
            ORDER BY operation_id LIMIT 1""",
            (file_id, path, ino, size, mtime, raw_sha256, raw_sha256)).fetchone()
        if step is None:
            return False
        path, ino, size, mtime = step
        if [path, ino, size, mtime] == [identity[0], *identity[2:]]:
            return True
    return False


def _snapshot(conn, row, *, allow_inactive=False):
    result = {}
    for key, fpkey in (("candidate_file_id", "left_fingerprint_id"), ("reference_file_id", "right_fingerprint_id")):
        file_id = row[key]
        f = conn.execute("SELECT f.*, fp.file_id AS fp_file_id, fp.raw_sha256, fp.canonical_path AS fp_path, fp.dev AS fp_dev, fp.ino AS fp_ino, fp.size AS fp_size, fp.mtime_ns AS fp_mtime FROM files f JOIN fingerprints fp ON fp.fingerprint_id=f.current_fingerprint_id WHERE f.file_id=?", (file_id,)).fetchone()
        if not f or f['fp_file_id'] != file_id or not _SHA.fullmatch(f['raw_sha256'] or ''):
            raise ValueError('review fingerprint is stale')
        reviewed_id = row[fpkey]
        reviewed = conn.execute('SELECT file_id, raw_sha256 FROM fingerprints WHERE fingerprint_id=?', (reviewed_id,)).fetchone() if reviewed_id is not None else None
        if reviewed_id is not None and (not reviewed or reviewed['file_id'] != file_id or (reviewed['raw_sha256'] is not None and reviewed['raw_sha256'] != f['raw_sha256'])):
            raise ValueError('reviewed bytes differ from current fingerprint')
        identity = [f['canonical_path'], f['dev'], f['ino'], f['size'], f['mtime_ns']]
        recorded = [f['fp_path'], f['fp_dev'], f['fp_ino'], f['fp_size'], f['fp_mtime']]
        # APFS device drift: the files row was rebound to the mount's new
        # st_dev while the fingerprint (immutable evidence) keeps the old one.
        # Same path, inode, size and mtime is not a content change; the
        # recorders hash the bytes, and the files row is checked on disk below.
        device_only = identity != recorded and identity[0] == recorded[0] and identity[2:] == recorded[2:]
        moved = identity != recorded and not device_only and _moved_since_fingerprint(conn, file_id, recorded, identity, f['raw_sha256'])
        if identity != recorded and not device_only and not moved and (f['active'] or not allow_inactive or reviewed is None or reviewed['raw_sha256'] != f['raw_sha256']):
            raise ValueError('file and fingerprint identity disagree')
        if f['active'] or allow_inactive:
            stat = os.stat(f['canonical_path'], follow_symlinks=False)
            if not S_ISREG(stat.st_mode) or [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns] != identity[1:]:
                raise ValueError('file identity is stale')
        elif not allow_inactive:
            raise ValueError('inactive review file')
        result[file_id] = {'fingerprint_id': f['current_fingerprint_id'], 'review_fingerprint_id': reviewed_id, 'identity': identity, 'raw_sha256': f['raw_sha256']}
    return result


def _assessment(row):
    try:
        value = json.loads(row['evidence_json'] or '{}')
        return value.get('ai_review_assessment') if isinstance(value, dict) else None
    except (ValueError, TypeError):
        return None


def _same_assessed_files(conn, assessed, current):
    if not isinstance(assessed, dict) or assessed.keys() != current.keys():
        return False
    for file_id, now in current.items():
        old = assessed[file_id]
        if not isinstance(old, dict) or any(old.get(k) != now[k] for k in ('review_fingerprint_id', 'raw_sha256')):
            return False
        if old.get('identity') == now['identity']:
            continue
        identity = old.get('identity')
        if not isinstance(identity, list) or len(identity) != 5:
            return False
        operation = conn.execute("""SELECT 1 FROM operations WHERE file_id=? AND state='committed'
            AND action IN ('user_queue_accept', 'user_quarantine') AND source_path=?
            AND source_dev=? AND source_ino=? AND expected_size=? AND expected_mtime_ns=?
            AND source_sha256=? AND COALESCE(dest_path, quarantine_path)=?
            AND destination_dev=? AND destination_ino=? AND destination_size=?
            AND destination_mtime_ns=? AND destination_sha256=?""",
            (file_id, *identity, now['raw_sha256'], *now['identity'], now['raw_sha256'])).fetchone()
        if not operation:
            return False
    return True


def assessed_review_route(conn, review_row):
    """The route a valid AI assessment gives this review, or None if none does."""
    assessment = _assessment(review_row)
    if not isinstance(assessment, dict):
        return None
    try:
        route = assessment['disposition']
        if assessment['version'] != 1 or assessment['actor'] != 'ai' or route not in _ROUTES:
            return None
        if any(not isinstance(assessment[k], str) or not assessment[k].strip() for k in ('classification', 'reason', 'evidence_path', 'run_id')) or not _SHA.fullmatch(assessment['evidence_sha256']):
            return None
        if not _valid_evidence(assessment['evidence_path'], assessment['evidence_sha256']):
            return None
        snapshot = _snapshot(conn, review_row, allow_inactive=route == 'resolved')
        if not _same_assessed_files(conn, assessment['files'], snapshot) or assessment['raw_sha256_by_file_id'] != {k: v['raw_sha256'] for k, v in snapshot.items()}:
            return None
        if route == 'resolved' and review_row['state'] in ('pending', 'deferred'):
            return None
        return route
    except (KeyError, TypeError, ValueError, OSError):
        return None


def get_review_route(conn, review_row):
    return assessed_review_route(conn, review_row) or 'human'


def record_ai_review_assessment(conn, review_id, *, expected_raw_sha256: Mapping[str, str], disposition: str, classification: str, reason: str, evidence_path: str, evidence_sha256: str, run_id: str) -> dict:
    if disposition not in _ROUTES or any(not isinstance(v, str) or not v.strip() for v in (classification, reason, evidence_path, run_id)) or not isinstance(evidence_sha256, str) or not _SHA.fullmatch(evidence_sha256):
        raise ValueError('invalid AI assessment')
    if not _valid_evidence(evidence_path, evidence_sha256):
        raise ValueError('AI assessment evidence missing or SHA mismatch')
    run = decision_store.assert_active_actual_run(conn, run_id)
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review_id,)).fetchone()
    if row is None:
        raise KeyError(review_id)
    if (disposition == 'resolved') != (row['state'] not in ('pending', 'deferred')):
        raise ValueError('resolved assessment requires a closed review; other routes require an open review')
    snapshot = _snapshot(conn, row, allow_inactive=disposition == 'resolved')
    if dict(expected_raw_sha256) != {k: v['raw_sha256'] for k, v in snapshot.items()}:
        raise ValueError('expected raw SHA does not match current fingerprints')
    from mutation_io import inspect_regular_file
    for file_id, entry in snapshot.items():
        f = conn.execute('SELECT * FROM files WHERE file_id=?', (file_id,)).fetchone()
        evidence = inspect_regular_file(f['canonical_path'])
        if evidence.sha256 != entry['raw_sha256'] or [evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns] != entry['identity'][1:]:
            raise ValueError('fresh file SHA or identity mismatch')
        if not f['active']:
            try:
                decision_store.assert_manifest_source(run, f['canonical_path'], 'temp_root', evidence, conn=conn)
            except RuntimeError as exc:
                if not str(exc).startswith(('actual run manifest does not authorize source:', 'actual run manifest source identity is stale:')):
                    raise
                from mutation_io import evidence_matches
                operations = conn.execute("SELECT * FROM operations WHERE run_id=? AND file_id=? AND quarantine_path=? AND action='user_quarantine' AND state='committed'", (run_id, file_id, f['canonical_path'])).fetchall()
                if not any((expected := decision_store._operation_evidence(op, 'destination')) is not None and evidence_matches(evidence, expected) for op in operations):
                    raise
        elif f['source'] == 'house':
            decision_store.assert_manifest_or_same_run_house_source(conn, run, f['canonical_path'], evidence)
        elif f['source'] == 'queue':
            decision_store.assert_manifest_or_same_run_queue_source(conn, run, f['canonical_path'], evidence, file_id=file_id)
        else:
            decision_store.assert_manifest_source(run, f['canonical_path'], 'temp_root', evidence, conn=conn)
    try:
        payload = json.loads(row['evidence_json'] or '{}')
        if not isinstance(payload, dict):
            raise ValueError('review evidence must be an object')
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError('review evidence is malformed') from exc
    assessment = {'version': 1, 'actor': 'ai', 'disposition': disposition, 'classification': classification, 'reason': reason, 'evidence_path': evidence_path, 'evidence_sha256': evidence_sha256, 'run_id': run_id, 'raw_sha256_by_file_id': dict(expected_raw_sha256), 'files': snapshot}
    payload['ai_review_assessment'] = assessment
    conn.execute("UPDATE review_items SET evidence_json=?, state=CASE WHEN ? IN ('preserve','ai_followup') THEN 'deferred' ELSE state END, updated_at=CURRENT_TIMESTAMP WHERE review_id=?", (json.dumps(payload, ensure_ascii=False), disposition, review_id))
    return assessment


def record_batch_human_route(conn, review_id, *, expected_raw_sha256: Mapping[str, str], classification: str,
                             reason: str, evidence_path: str, evidence_sha256: str, batch_id: str) -> dict:
    """Stage 2: the approved AI opinion that a person must judge an open relation.

    No actual run moves the files, so instead of a run manifest both files'
    current fingerprint, on-disk identity and bytes must be the ones the AI
    read. The route is the same ``human`` one the dashboard and the review
    queue read; it never creates a decision (caller's transaction).
    """
    if any(not isinstance(v, str) or not v.strip() for v in (classification, reason, evidence_path, batch_id)) \
            or not isinstance(evidence_sha256, str) or not _SHA.fullmatch(evidence_sha256):
        raise ValueError('invalid AI assessment')
    if not _valid_evidence(evidence_path, evidence_sha256):
        raise ValueError('AI assessment evidence missing or SHA mismatch')
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review_id,)).fetchone()
    if row is None:
        raise KeyError(review_id)
    if row['state'] not in ('pending', 'deferred'):
        raise ValueError('a human route requires an open review')
    snapshot = _snapshot(conn, row)
    if dict(expected_raw_sha256) != {k: v['raw_sha256'] for k, v in snapshot.items()}:
        raise ValueError('expected raw SHA does not match current fingerprints')
    from mutation_io import inspect_regular_file
    for entry in snapshot.values():
        evidence = inspect_regular_file(entry['identity'][0])
        if evidence.sha256 != entry['raw_sha256'] or [evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns] != entry['identity'][1:]:
            raise ValueError('fresh file SHA or identity mismatch')
    try:
        payload = json.loads(row['evidence_json'] or '{}')
        if not isinstance(payload, dict):
            raise ValueError('review evidence must be an object')
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError('review evidence is malformed') from exc
    assessment = {'version': 1, 'actor': 'ai', 'disposition': 'human', 'classification': classification,
                  'reason': reason, 'evidence_path': evidence_path, 'evidence_sha256': evidence_sha256,
                  'run_id': batch_id, 'source': 'stage2_review_batch',
                  'raw_sha256_by_file_id': dict(expected_raw_sha256), 'files': snapshot}
    payload['ai_review_assessment'] = assessment
    conn.execute('UPDATE review_items SET evidence_json=?, updated_at=CURRENT_TIMESTAMP WHERE review_id=?',
                 (json.dumps(payload, ensure_ascii=False), review_id))
    return assessment


def inherit_assessment(conn, review_id):
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review_id,)).fetchone()
    for old in conn.execute('SELECT * FROM review_items WHERE review_id != ? AND ((candidate_file_id=? AND reference_file_id=?) OR (candidate_file_id=? AND reference_file_id=?)) ORDER BY review_id DESC', (review_id, row['candidate_file_id'], row['reference_file_id'], row['reference_file_id'], row['candidate_file_id'])):
        if get_review_route(conn, old) not in ('preserve', 'ai_followup') or not isinstance(_assessment(old), dict):
            continue
        try:
            snapshot = _snapshot(conn, row)
            assessment = _assessment(old)
            if assessment['raw_sha256_by_file_id'] != {k: v['raw_sha256'] for k, v in snapshot.items()}:
                continue
            payload = json.loads(row['evidence_json'] or '{}')
            if not isinstance(payload, dict):
                return
            payload['ai_review_assessment'] = {**assessment, 'files': snapshot, 'inherited_from_review_id': old['review_id']}
            conn.execute('UPDATE review_items SET evidence_json=? WHERE review_id=?', (json.dumps(payload, ensure_ascii=False), review_id))
            return
        except (ValueError, TypeError, OSError):
            continue
