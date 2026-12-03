import hashlib
import os
from pathlib import Path

import decision_store
import library_catalog
import library_explorer
import mutation_io
import review_routing
import dedup_mutations
import pytest
from dedup_mutations import _ensure_intake_fingerprint, _file_state


def fixture(tmp_path):
    house, temp = tmp_path / 'house', tmp_path / 'temp'
    house.mkdir(); temp.mkdir()
    db = tmp_path / 'state.sqlite3'
    conn = decision_store.initialize_state_db(db)
    ids = []
    for i in range(3):
        p = house / f'{i}.txt'
        p.write_text(f'content {i}')
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, p, source='house')
        ids.append(row['file_id'])
        _ensure_intake_fingerprint(conn, _file_state(conn, row['file_id']))
    review = decision_store.add_review_item(conn, candidate_file_id=ids[0], reference_file_id=ids[1], classification='test')
    backup = tmp_path / 'backup.sqlite3'
    decision_store.backup_state_db(conn, backup)
    decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    run, _ = decision_store.prepare_actual_run(db, house, temp)
    return conn, db, house, temp, ids, review, run


def record(conn, review, run, route, *, evidence_path=None, evidence_sha256=None):
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    hashes = {fid: conn.execute('SELECT fp.raw_sha256 FROM files f JOIN fingerprints fp ON fp.fingerprint_id=f.current_fingerprint_id WHERE f.file_id=?', (fid,)).fetchone()[0] for fid in (row['candidate_file_id'], row['reference_file_id'])}
    if evidence_path is None:
        evidence_path = Path(conn.execute('PRAGMA database_list').fetchone()[2]).parent / 'assessment-evidence.txt'
        if not evidence_path.exists():
            evidence_path.write_bytes(b'review evidence')
    if evidence_sha256 is None:
        evidence_sha256 = hashlib.sha256(b'review evidence').hexdigest()
    return review_routing.record_ai_review_assessment(conn, review, expected_raw_sha256=hashes, disposition=route, classification='read', reason='reviewed', evidence_path=str(evidence_path), evidence_sha256=evidence_sha256, run_id=run)


@pytest.mark.parametrize('invalid', ['missing', 'wrong_sha', 'symlink', 'directory', 'fifo'])
def test_record_rejects_invalid_evidence(tmp_path, invalid):
    conn, db, house, temp, ids, review, run = fixture(tmp_path)
    path = tmp_path / 'evidence'
    if invalid == 'directory':
        path.mkdir()
    elif invalid == 'fifo':
        os.mkfifo(path)
    elif invalid != 'missing':
        target = tmp_path / 'target'
        target.write_bytes(b'review evidence')
        if invalid == 'symlink':
            path.symlink_to(target)
        else:
            path.write_bytes(b'review evidence')
    sha = '0' * 64 if invalid == 'wrong_sha' else hashlib.sha256(b'review evidence').hexdigest()
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with pytest.raises(ValueError, match='evidence'):
            record(conn, review, run, 'preserve', evidence_path=path, evidence_sha256=sha)
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    assert review_routing._assessment(row) is None
    assert review_routing.get_review_route(conn, row) == 'human'
    conn.close()


@pytest.mark.parametrize('change', ['deleted', 'changed', 'wrong_sha'])
def test_invalidated_evidence_fails_closed_for_query_and_inheritance(tmp_path, change):
    conn, db, house, temp, ids, review, run = fixture(tmp_path)
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with decision_store.transaction(conn):
            assessment = record(conn, review, run, 'preserve')
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    assert review_routing.get_review_route(conn, row) == 'preserve'
    evidence = Path(assessment['evidence_path'])
    if change == 'deleted':
        evidence.unlink()
    elif change == 'changed':
        evidence.write_bytes(b'changed evidence')
    else:
        import json
        payload = json.loads(row['evidence_json'])
        payload['ai_review_assessment']['evidence_sha256'] = '0' * 64
        with decision_store.transaction(conn):
            conn.execute('UPDATE review_items SET evidence_json=? WHERE review_id=?', (json.dumps(payload), review))
        row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    assert review_routing.get_review_route(conn, row) == 'human'
    inherited = decision_store.add_review_item(conn, candidate_file_id=ids[1], reference_file_id=ids[0], classification='new')
    new = conn.execute('SELECT * FROM review_items WHERE review_id=?', (inherited,)).fetchone()
    assert review_routing.get_review_route(conn, new) == 'human'
    assert review_routing._assessment(new) is None
    conn.close()


def test_routes_staleness_inheritance_and_no_human_decision(tmp_path):
    conn, db, house, temp, ids, review, run = fixture(tmp_path)
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with decision_store.transaction(conn):
            record(conn, review, run, 'ai_followup')
    assert conn.execute('SELECT COUNT(*) FROM decisions').fetchone()[0] == 0
    assert library_catalog.review_queue_listing(db, temp)['total_visible'] == 0
    assert library_catalog.review_queue_listing(db, temp, audience='ai_followup')['total_visible'] == 1
    assert library_explorer.file_listing(db, source='review')['total'] == 0
    with decision_store.transaction(conn):
        conn.execute("UPDATE review_items SET state='superseded' WHERE review_id=?", (review,))
    inherited = decision_store.add_review_item(conn, candidate_file_id=ids[1], reference_file_id=ids[0], classification='new')
    assert review_routing.get_review_route(conn, conn.execute('SELECT * FROM review_items WHERE review_id=?', (inherited,)).fetchone()) == 'ai_followup'
    other = decision_store.add_review_item(conn, candidate_file_id=ids[0], reference_file_id=ids[2], classification='new')
    assert review_routing.get_review_route(conn, conn.execute('SELECT * FROM review_items WHERE review_id=?', (other,)).fetchone()) == 'human'
    (house / '0.txt').write_text('changed content')
    with decision_store.transaction(conn):
        decision_store.reconcile_file_metadata(conn, house / '0.txt', source='house')
    _ensure_intake_fingerprint(conn, _file_state(conn, ids[0]))
    # A stale or missing AI assessment sends the relation back to the AI
    # (stage 2), not to a person: the queue agrees with the dashboard.
    assert library_catalog.review_queue_listing(db, temp)['total_visible'] == 0
    assert library_catalog.review_queue_listing(db, temp, audience='ai_followup')['total_visible'] == 2
    # Pages of one: each item carries its pair's file IDs for the compare link.
    first = library_catalog.review_queue_listing(db, temp, audience='ai_followup', limit=1)
    second = library_catalog.review_queue_listing(db, temp, audience='ai_followup', limit=1, cursor=first['next_cursor'])
    assert first['next_cursor'] == '1' and second['next_cursor'] is None
    paged = first['items'] + second['items']
    assert len({item['review_id'] for item in paged}) == 2
    for item in paged:
        row = conn.execute('SELECT candidate_file_id, reference_file_id FROM review_items WHERE review_id=?', (item['review_id'],)).fetchone()
        assert (item['candidate_file_id'], item['reference_file_id']) == tuple(row)
    assert library_explorer.file_listing(db, source='review')['total'] == 3
    with decision_store.transaction(conn):
        conn.execute("UPDATE review_items SET state='superseded' WHERE review_id=?", (inherited,))
    changed = decision_store.add_review_item(conn, candidate_file_id=ids[0], reference_file_id=ids[1], classification='new')
    assert review_routing.get_review_route(conn, conn.execute('SELECT * FROM review_items WHERE review_id=?', (changed,)).fetchone()) == 'human'
    conn.close()


def test_preserve_malformed_and_physical_dedup(tmp_path):
    conn, db, house, temp, ids, review, run = fixture(tmp_path)
    warning = temp / 'trash_bin' / 'warning'; warning.mkdir(parents=True)
    queued = warning / 'queued.txt'; queued.write_text('queued')
    with decision_store.transaction(conn):
        conn.execute('UPDATE review_items SET queue_path=? WHERE review_id=?', (str(queued), review))
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with decision_store.transaction(conn):
            record(conn, review, run, 'preserve')
    assert library_catalog.review_queue_listing(db, temp)['total_visible'] == 0
    assert library_catalog.review_queue_listing(db, temp, audience='preserve')['total_visible'] == 1
    with decision_store.transaction(conn):
        conn.execute('UPDATE review_items SET evidence_json=? WHERE review_id=?', ('{bad', review))
    # A malformed assessment is no assessment: the AI reads the relation again.
    assert library_catalog.review_queue_listing(db, temp)['total_visible'] == 0
    malformed = library_catalog.review_queue_listing(db, temp, audience='ai_followup')
    assert [item['route'] for item in malformed['items']] == ['unclassified']
    conn.close()


def test_api_default_and_exact_history(tmp_path):
    import library_server
    conn, db, house, temp, ids, review, run = fixture(tmp_path)
    warning = temp / 'trash_bin' / 'warning'
    warning.mkdir(parents=True)
    (warning / 'orphan.txt').write_text('unclassified')
    exact = temp / 'trash_bin' / 'exact_quarantine'
    exact.mkdir(parents=True)
    (exact / 'exact.txt').write_text('history')
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with decision_store.transaction(conn):
            record(conn, review, run, 'ai_followup')
    conn.close()
    frontend = tmp_path / 'dist'; frontend.mkdir()
    (frontend / 'index.html').write_text('test')
    index = tmp_path / 'index.json'; index.write_text('{}')
    app = library_server.create_app(state_db=db, house_dir=house, temp_dir=temp,
        index_path=index, runtime_dir=tmp_path / 'runtime', frontend_dist=frontend, project_root=tmp_path)
    app.config.update(TESTING=True)
    client = app.test_client()
    default = client.get('/api/review/queue').get_json()['data']
    assert default['audience'] == 'human' and default['total_visible'] == 0
    assert default['audience_counts']['ai_followup'] == 2
    all_items = client.get('/api/review/queue?audience=all').get_json()['data']
    assert {item['route'] for item in all_items['items']} == {'ai_followup', 'resolved', 'unclassified'}
    followup = client.get('/api/review/queue?audience=ai_followup').get_json()['data']
    assert followup['total_visible'] == 2
    assert {item['route'] for item in followup['items']} == {'ai_followup', 'unclassified'}


def test_managed_accept_quarantine_and_resolved_assessment(tmp_path):
    house, temp = tmp_path / 'house', tmp_path / 'temp'
    house.mkdir(); temp.mkdir()
    conn = decision_store.initialize_state_db(tmp_path / 'state.sqlite3')
    paths = [temp / 'queued.txt', house / 'discard.txt']
    ids = []
    for path, source in zip(paths, ('queue', 'house')):
        path.write_text('reviewed ' + source)
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, path, source=source)
        ids.append(row['file_id'])
        _ensure_intake_fingerprint(conn, _file_state(conn, row['file_id']))
    review = decision_store.add_review_item(conn, candidate_file_id=ids[0], reference_file_id=ids[1], classification='test')
    original = tuple(conn.execute('SELECT left_fingerprint_id, right_fingerprint_id FROM review_items WHERE review_id=?', (review,)).fetchone())
    backup = tmp_path / 'backup.sqlite3'
    decision_store.backup_state_db(conn, backup)
    decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    run, _ = decision_store.prepare_actual_run(tmp_path / 'state.sqlite3', house, temp)
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with decision_store.transaction(conn):
            record(conn, review, run, 'ai_followup')
        dedup_mutations.user_queue_accept_to_house(conn, file_id=ids[0], destination=house / 'accepted.txt', run_id=run)
        # Model the subsequent scanner fingerprint upsert without modifying old evidence.
        with decision_store.transaction(conn):
            conn.execute('UPDATE files SET current_fingerprint_id=NULL WHERE file_id=?', (ids[0],))
        _ensure_intake_fingerprint(conn, _file_state(conn, ids[0]))
        row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
        assert review_routing.get_review_route(conn, row) == 'ai_followup'
        dedup_mutations.user_quarantine(conn, source_file_id=ids[1], keep_file_id=ids[0], quarantine_dir=temp / 'quarantine', run_id=run)
        with decision_store.transaction(conn):
            record(conn, review, run, 'resolved')
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    assert (row['left_fingerprint_id'], row['right_fingerprint_id']) == original
    assert review_routing.get_review_route(conn, row) == 'resolved'
    quarantine = conn.execute('SELECT canonical_path FROM files WHERE file_id=?', (ids[1],)).fetchone()[0]
    from pathlib import Path
    Path(quarantine).write_text('changed quarantine bytes')
    assert review_routing.get_review_route(conn, row) == 'human'
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with pytest.raises(ValueError):
            record(conn, review, run, 'resolved')
    conn.close()


def test_missing_review_sha_requires_fresh_explicit_sha(tmp_path):
    conn, db, house, temp, ids, review, run = fixture(tmp_path)
    with decision_store.transaction(conn):
        old_fp = conn.execute('SELECT left_fingerprint_id FROM review_items WHERE review_id=?', (review,)).fetchone()[0]
        missing_sha_fp = conn.execute("INSERT INTO fingerprints(file_id, canonical_path, size, mtime_ns, normalizer_version, fingerprint_version, dev, ino, status) SELECT file_id, canonical_path, size, mtime_ns, normalizer_version, 'old-no-sha', dev, ino, status FROM fingerprints WHERE fingerprint_id=?", (old_fp,)).lastrowid
        conn.execute('UPDATE review_items SET left_fingerprint_id=? WHERE review_id=?', (missing_sha_fp, review))
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        hashes = {fid: conn.execute('SELECT fp.raw_sha256 FROM files f JOIN fingerprints fp ON fp.fingerprint_id=f.current_fingerprint_id WHERE f.file_id=?', (fid,)).fetchone()[0] for fid in ids[:2]}
        hashes[ids[0]] = '0' * 64
        evidence = tmp_path / 'explicit-evidence.txt'
        evidence.write_bytes(b'review evidence')
        with pytest.raises(ValueError, match='expected raw SHA does not match current fingerprints'):
            review_routing.record_ai_review_assessment(conn, review, expected_raw_sha256=hashes, disposition='preserve', classification='read', reason='reviewed', evidence_path=str(evidence), evidence_sha256=hashlib.sha256(evidence.read_bytes()).hexdigest(), run_id=run)
        with decision_store.transaction(conn):
            record(conn, review, run, 'preserve')
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    assert review_routing.get_review_route(conn, row) == 'preserve'
    conn.close()


def test_inherits_preserve_after_managed_accept_and_fingerprint_refresh(tmp_path):
    house, temp = tmp_path / 'house', tmp_path / 'temp'
    house.mkdir(); temp.mkdir()
    conn = decision_store.initialize_state_db(tmp_path / 'state.sqlite3')
    ids = []
    for path, source in ((temp / 'queued.txt', 'queue'), (house / 'other.txt', 'house')):
        path.write_text('original ' + source)
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, path, source=source)
        ids.append(row['file_id'])
        _ensure_intake_fingerprint(conn, _file_state(conn, row['file_id']))
    review = decision_store.add_review_item(conn, candidate_file_id=ids[0], reference_file_id=ids[1], classification='test')
    backup = tmp_path / 'backup.sqlite3'
    decision_store.backup_state_db(conn, backup)
    decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    run, _ = decision_store.prepare_actual_run(tmp_path / 'state.sqlite3', house, temp)
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with decision_store.transaction(conn):
            record(conn, review, run, 'preserve')
        old_evidence = conn.execute('SELECT evidence_json FROM review_items WHERE review_id=?', (review,)).fetchone()[0]
        destination = house / 'accepted.txt'
        dedup_mutations.user_queue_accept_to_house(conn, file_id=ids[0], destination=destination, run_id=run)
        with decision_store.transaction(conn):
            conn.execute('UPDATE files SET current_fingerprint_id=NULL WHERE file_id=?', (ids[0],))
        _ensure_intake_fingerprint(conn, _file_state(conn, ids[0]))
    old = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    assert review_routing.get_review_route(conn, old) == 'preserve'
    inherited = decision_store.add_review_item(conn, candidate_file_id=ids[1], reference_file_id=ids[0], classification='new')
    new = conn.execute('SELECT * FROM review_items WHERE review_id=?', (inherited,)).fetchone()
    assert review_routing.get_review_route(conn, new) == 'preserve'
    assert conn.execute('SELECT evidence_json FROM review_items WHERE review_id=?', (review,)).fetchone()[0] == old_evidence
    assert review_routing._assessment(new)['inherited_from_review_id'] == review
    assert conn.execute('SELECT COUNT(*) FROM decisions').fetchone()[0] == 0
    destination.write_text('changed content')
    with decision_store.transaction(conn):
        decision_store.reconcile_file_metadata(conn, destination, source='house')
    _ensure_intake_fingerprint(conn, _file_state(conn, ids[0]))
    changed = decision_store.add_review_item(conn, candidate_file_id=ids[0], reference_file_id=ids[1], classification='changed')
    changed_row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (changed,)).fetchone()
    assert review_routing.get_review_route(conn, changed_row) == 'human'
    assert review_routing._assessment(changed_row) is None
    conn.close()


def test_closed_relation_keeps_active_queue_file_in_ai_backlog(tmp_path):
    conn, db, house, temp, ids, review, run = fixture(tmp_path)
    warning = temp / 'trash_bin' / 'warning'
    warning.mkdir(parents=True)
    path = warning / 'unreviewed.txt'
    path.write_text('still needs investigation')
    with decision_store.transaction(conn):
        queued = decision_store.reconcile_file_metadata(conn, path, source='queue')
    _ensure_intake_fingerprint(conn, _file_state(conn, queued['file_id']))
    old = decision_store.add_review_item(conn, candidate_file_id=queued['file_id'], reference_file_id=ids[0], classification='old')
    with decision_store.transaction(conn):
        conn.execute("UPDATE review_items SET state='superseded', queue_path=? WHERE review_id=?", (str(path), old))
    conn.close()
    followup = library_catalog.review_queue_listing(db, temp, audience='ai_followup')
    queued = [item for item in followup['items'] if item.get('path') == str(path)]
    assert len(queued) == 1 and queued[0]['route'] == 'unclassified'
    # The fixture's open relation has no AI assessment yet: it waits for the
    # AI (stage 2), as the dashboard counts it, not for a person.
    assert followup['total_visible'] == 2
    assert followup['audience_counts']['human'] == 0


def test_dashboard_separates_ai_pending_from_ai_sent_to_a_person(tmp_path):
    import library_server

    conn, db, house, temp, ids, review, run = fixture(tmp_path)
    second = decision_store.add_review_item(conn, candidate_file_id=ids[2], reference_file_id=ids[1], classification='test')
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    # Nobody has settled it yet: it waits for the AI, not for a person.
    assert review_routing.assessed_review_route(conn, row) is None
    assert review_routing.get_review_route(conn, row) == 'human'
    with mutation_io.mutation_lock_for_roots(house, temp, 'test-routing'):
        with decision_store.transaction(conn):
            record(conn, review, run, 'human')
    row = conn.execute('SELECT * FROM review_items WHERE review_id=?', (review,)).fetchone()
    assert review_routing.assessed_review_route(conn, row) == 'human'
    conn.close()

    counts = library_server._dashboard_counts(db)
    assert (counts['ai_pending_reviews'], counts['human_check_reviews']) == (1, 1)
    assert counts['pending_reviews'] == 2
    assert second
