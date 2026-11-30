import hashlib
import json
from pathlib import Path

import copy_selection
import decision_store
import duplicate_auditor
from copy_selection import assess_copy_pair
from text_preview import NormalizedLineSequence
from public_tests.test_ordered_body_dedup_1_4_1 import _prepare_managed_reference, _run
from scanner import generate_file_list


def _lines(start=0, end=6000):
    return [f"기록{n:05d}:" + hashlib.sha256(str(n).encode()).hexdigest()
            + "고유한사건의전개와인물의행동을기록한합성문장입니다." for n in range(start, end)]


def _sequence(lines):
    lines = tuple(lines)
    return NormalizedLineSequence('fixture', 0, 0, 1, 1, 0, lines,
                                  tuple(map(len, lines)), sum(map(len, lines)), 0)


def test_shorter_complete_copy_beats_longer_repeated_wrong_chapter():
    good = _lines()
    bad = good[:2000] + good[1000:1070] + good[2060:]
    result = assess_copy_pair(_sequence(good), _sequence(bad))
    assert result['action'] == 'prefer_copy' and result['preferred_side'] == 'left'
    assert result['repetitive_or_interface_chars']['right'] > 0
    assert result['left_to_right']['coverage_ppm'] >= 950000


def test_later_tail_and_missing_middle_are_merge_review_not_automatic_discard():
    older = _lines()
    newer = older[:2000] + older[2060:] + _lines(7000, 7200)
    evidence = assess_copy_pair(_sequence(older), _sequence(newer))
    assert evidence['action'] == 'ai_review_merge'
    assert {g['kind'] for g in evidence['gaps']} >= {'anchored_missing_passage_candidate', 'tail_extension_candidate'}


def test_small_unique_revisions_keep_the_95_percent_contract():
    old = _lines(); new = old.copy()
    for i in range(20, len(new), 300):
        new[i] += '새문장'
    evidence = assess_copy_pair(_sequence(old), _sequence(new))
    assert evidence['action'] == 'policy_default'
    assert evidence['left_to_right']['coverage_ppm'] >= 950000


def test_reordered_scene_is_not_a_missing_scene():
    old = _lines(); new = old[:2000] + old[2060:4000] + old[2000:2060] + old[4000:]
    evidence = assess_copy_pair(_sequence(old), _sequence(new))
    assert not copy_selection.needs_copy_review(evidence)
    assert any(g['kind'] == 'repeat_or_reorder' for g in evidence['gaps'])


def test_whole_gap_search_not_first_common_probe():
    old = _lines(); old[1000:1003] = old[2000:2003]
    new = old[:2000] + old[2060:] + _lines(7000, 7200)
    evidence = assess_copy_pair(_sequence(old), _sequence(new))
    assert evidence['action'] == 'ai_review_merge'


def test_real_afterword_is_not_interface_noise():
    old = _lines(); extra = ['작가후기'] + _lines(8000, 8100)
    evidence = assess_copy_pair(_sequence(old), _sequence(old + extra))
    assert evidence['repetitive_or_interface_chars']['right'] == 0
    assert any(g['kind'] == 'tail_extension_candidate' for g in evidence['gaps'])


def test_search_budget_is_explicit_not_successful_no_hole(monkeypatch):
    old = _lines(); new = old[:2000] + old[2060:]
    monkeypatch.setattr(copy_selection, 'MAX_SEARCH_CHARS', 0)
    evidence = assess_copy_pair(_sequence(old), _sequence(new))
    assert evidence['status'] == 'coverage_limited'
    assert copy_selection.needs_copy_review(evidence)


def test_identity_threshold_cannot_be_created_by_copy_choice():
    left = _sequence(_lines(0, 3000)); right = _sequence(_lines(3000, 6000))
    evidence = assess_copy_pair(left, right)
    assert evidence['left_to_right']['coverage_ppm'] == 0


def test_self_repeat_must_keep_at_least_one_surviving_scene():
    base = _lines(); scene = _lines(9000, 9030)
    repeated = base[:2000]+scene+base[2000:4000]+scene+base[4000:]
    evidence = assess_copy_pair(_sequence(base), _sequence(repeated))
    assert evidence['preferred_side'] == 'right'
    assert evidence['action'] == 'prefer_copy'


def test_uninspected_short_chapter_blocks_copy_selection():
    base = _lines(0, 20000); right = []
    for i in range(20):
        right += base[i*1000:(i+1)*1000]
        if i < 16:
            right += base[100:130]
        elif i == 17:
            right += ['888화기록되지않은사건']+_lines(25000,25008)
    evidence = assess_copy_pair(_sequence(base), _sequence(right))
    assert evidence['status'] == 'coverage_limited'
    assert evidence['uninspected_material_gaps'] > 0
    assert copy_selection.needs_copy_review(evidence)


def test_large_two_sided_replacement_needs_AI_but_small_edits_do_not():
    left = _lines(); right=left[:2000]+_lines(9000,9060)+left[2060:]+_lines(10000,10100)
    evidence = assess_copy_pair(_sequence(left),_sequence(right))
    assert evidence['left_to_right']['coverage_ppm'] >= 950000
    assert evidence['action'] == 'ai_review'


def test_large_paragraph_with_tiny_character_changes_is_not_dual_copy_rule():
    base = _lines(); edited=base.copy()
    for i in range(2000,2030):
        edited[i]+='!'
    evidence=assess_copy_pair(_sequence(base),_sequence(edited))
    assert not copy_selection.needs_copy_review(evidence)


def test_common_islands_do_not_hide_a_missing_scene():
    base = _lines(); scene = _lines(25000,25036)
    # Six substantial missing fragments share short lines. The counterpart
    # contains those common islands, not the surrounding missing passage.
    left=base[:2000];right=base[:2000]
    for n in range(6):
        island='공통대화'+str(n)+'이장면에서반복되는짧은문장입니다.'
        left+=scene[n*6:(n+1)*6]+[island]
        right+=[island]
    left+=base[2000:];right+=base[2000:]
    evidence=assess_copy_pair(_sequence(left),_sequence(right))
    assert evidence['action']=='prefer_copy' and evidence['preferred_side']=='left'
    assert any(g['kind']=='anchored_missing_passage_candidate'for g in evidence['gaps'])


def test_actual_intake_keeps_shorter_complete_and_records_lineage(tmp_path):
    good = _lines(); bad = good[:2000] + good[1000:1070] + good[2060:]
    house, temp, db, index, reference = _prepare_managed_reference(
        tmp_path, '사본선택 1-100 完.txt', '\n'.join(bad))
    incoming = temp/'사본선택 1-100 完 [배포].txt'; incoming.write_text('\n'.join(good))
    summary = _run(house, temp, db, index)
    assert summary['ordered_body_quarantine_count'] == 1
    assert not reference.exists() and not incoming.exists()
    with decision_store.connect_state_db_readonly(db) as c:
        active = c.execute("SELECT canonical_path FROM files WHERE source='house' AND active=1").fetchall()
        assert len(active) == 1 and Path(active[0][0]).read_text() == '\n'.join(good)
        operations = c.execute("SELECT * FROM operations WHERE action='user_quarantine' AND state='committed'").fetchall()
        assert len(operations) == 1
        evidence = [json.loads(r[0]) for r in c.execute('SELECT evidence_json FROM review_items')]
        assert any(e.get('copy_selection_revalidated', {}).get('quarantine_operation_id') == operations[0]['operation_id'] for e in evidence)
        assert decision_store.doctor_issues(c) == []


def test_actual_intake_preserves_both_for_source_span_review(tmp_path):
    older = _lines(); newer = older[:2000] + older[2060:] + _lines(7000, 7200)
    house, temp, db, index, reference = _prepare_managed_reference(
        tmp_path, '누락복구 1-100 完.txt', '\n'.join(older))
    incoming = temp/'누락복구 1-100 完 [배포].txt'; incoming.write_text('\n'.join(newer))
    summary = _run(house, temp, db, index)
    assert summary['ordered_body_quarantine_count'] == 0
    assert reference.exists() and incoming.exists()
    with decision_store.connect_state_db_readonly(db) as c:
        assert not c.execute("SELECT 1 FROM operations WHERE action IN ('user_quarantine','house_review_move')").fetchone()


def test_title_independent_sketch_recovers_only_review_candidate(tmp_path):
    house, temp = tmp_path/'house', tmp_path/'temp'; house.mkdir();temp.mkdir()
    old = _lines(); new = old.copy();new[2000] += '수정'
    (house/'서로다른표제 1-100.txt').write_text('\n'.join(old))
    (house/'전혀다른파일이름 1-100.txt').write_text('\n'.join(new))
    index = tmp_path/'file_index.json'
    generate_file_list([str(house)], str(tmp_path/'file_list.json'), str(index))
    args = duplicate_auditor.build_parser().parse_args(['--house',str(house),'--temp',str(temp),'--index',str(index),'--content-recall-sweep'])
    report = duplicate_auditor.run_audit(args)
    recalled = [r for r in report.results if 'global_content_signatures' in r['candidate_reasons']]
    assert recalled and all(r['evidence'].get('title_independent_candidate_only') for r in recalled)
    assert len(list(house.glob('*.txt'))) == 2


def test_legacy_sketch_coverage_is_explicit_and_sweep_is_readonly(tmp_path, monkeypatch):
    house, temp=tmp_path/'house',tmp_path/'temp';house.mkdir();temp.mkdir()
    for name in ('첫제목 1-100.txt','둘제목 1-100.txt'):
        (house/name).write_text('\n'.join(_lines()))
    index=tmp_path/'file_index.json';db=tmp_path/'state.sqlite3'
    generate_file_list([str(house)],str(tmp_path/'file_list.json'),str(index),state_db_path=str(db))
    args=duplicate_auditor.build_parser().parse_args(['--house',str(house),'--temp',str(temp),'--index',str(index),'--state-db',str(db),'--full-fingerprint-sweep'])
    from dataclasses import replace
    from text_preview import TextAnalysisCache
    analyze = TextAnalysisCache.analyze
    with monkeypatch.context() as older:
        def old_analysis(self, *a, **kw):
            return replace(analyze(self,*a,**kw),content_signatures=(),content_signature_version=None)
        older.setattr(TextAnalysisCache,'analyze',old_analysis)
        duplicate_auditor.run_audit(args)
    with decision_store.connect_state_db_readonly(db) as c:
        before=[tuple(r)for r in c.execute('SELECT * FROM fingerprints')]
    args.full_fingerprint_sweep=False;args.cache_write=False
    partial=duplicate_auditor.run_audit(args)
    assert partial.coverage_limited
    assert 'content_recall_missing_sketch_files' in partial.coverage_reasons
    args.content_recall_sweep=True
    supplemented=duplicate_auditor.run_audit(args)
    assert 'content_recall_missing_sketch_files' not in supplemented.coverage_reasons
    with decision_store.connect_state_db_readonly(db) as c:
        assert [tuple(r)for r in c.execute('SELECT * FROM fingerprints')]==before


def test_cached_limited_copy_result_still_reports_coverage_limit(tmp_path, monkeypatch):
    house,temp=tmp_path/'house',tmp_path/'temp';house.mkdir();temp.mkdir()
    body=_lines();changed=body[:2000]+body[2060:]
    (house/'부분검사 1-100.txt').write_text('\n'.join(body))
    (house/'부분검사 1-100 완.txt').write_text('\n'.join(changed))
    index=tmp_path/'file_index.json';db=tmp_path/'state.sqlite3'
    generate_file_list([str(house)],str(tmp_path/'file_list.json'),str(index),state_db_path=str(db))
    args=duplicate_auditor.build_parser().parse_args(['--house',str(house),'--temp',str(temp),'--index',str(index),'--state-db',str(db)])
    with monkeypatch.context()as bounded:
        bounded.setattr(copy_selection,'MAX_SEARCH_CHARS',0)
        first=duplicate_auditor.run_audit(args)
    assert 'copy_selection_limited_pairs'in first.coverage_reasons
    cached=duplicate_auditor.run_audit(args)
    assert cached.stats['pair_cache_hits']>0
    assert cached.coverage_limited and 'copy_selection_limited_pairs'in cached.coverage_reasons


def test_a_divider_inside_a_repeated_block_is_still_a_repeat():
    good = _lines()
    good[1030] = "-" * 12          # a scene divider inside the later-repeated block
    bad = good[:2000] + good[1000:1070] + good[2060:]
    result = assess_copy_pair(_sequence(good), _sequence(bad))
    assert result['action'] == 'prefer_copy' and result['preferred_side'] == 'left'
    assert 'right' not in copy_selection.unique_material_sides(result)


def test_recall_does_not_promote_a_proven_different_body(tmp_path, monkeypatch):
    house, temp = tmp_path/'house', tmp_path/'temp'; house.mkdir(); temp.mkdir()
    left = [f"왼쪽{n:05d}:" + hashlib.sha256(f"L{n}".encode()).hexdigest() + "왼쪽 작품만의 사건 전개입니다." for n in range(6000)]
    right = [f"오른{n:05d}:" + hashlib.sha256(f"R{n}".encode()).hexdigest() + "오른쪽 작품만의 사건 전개입니다." for n in range(6000)]
    (house/'첫째작품 1-100.txt').write_text('\n'.join(left))
    (house/'둘째작품 1-100.txt').write_text('\n'.join(right))
    index = tmp_path/'file_index.json'
    generate_file_list([str(house)], str(tmp_path/'file_list.json'), str(index))

    def recall_this_pair(records, **_kwargs):   # signatures matched (e.g. shared notices)
        paths = sorted(records)
        return [(paths[0], paths[1], {})], {}, []
    monkeypatch.setattr(duplicate_auditor, "recall_signature_pairs", recall_this_pair)
    args = duplicate_auditor.build_parser().parse_args(['--house',str(house),'--temp',str(temp),'--index',str(index),'--content-recall-sweep'])
    report = duplicate_auditor.run_audit(args)
    recalled = [r for r in report.results if 'global_content_signatures' in r['candidate_reasons']]
    assert recalled
    assert all(r['classification'] != 'longer_unresolved' for r in recalled), [r['classification'] for r in recalled]


def test_a_managed_variant_member_never_enters_the_cleanup_queue(tmp_path):
    import pytest

    from dedup_mutations import _ensure_intake_fingerprint, _file_state, house_review_move

    house, temp, state_db, _index, reference = _prepare_managed_reference(
        tmp_path, "관리 작품 1-3.txt", "관리 본문\n" * 50,
        extra_house_files=[("관리 작품 판본 1-3.txt", "관리 본문\n" * 50)],
    )
    conn = decision_store.connect_state_db(state_db)
    try:
        rows = {Path(row["canonical_path"]).name: row
                for row in conn.execute("SELECT file_id, canonical_path, variant_id FROM files")}
        member = rows["관리 작품 판본 1-3.txt"]["file_id"]
        _ensure_intake_fingerprint(conn, _file_state(conn, member))
        with decision_store.transaction(conn):
            # A non-representative, unprotected member of the managed variant.
            conn.execute(
                "UPDATE files SET variant_id = ?, assignment_state = 'managed', "
                "assignment_origin = 'human_decision' WHERE file_id = ?",
                (rows[reference.name]["variant_id"], member),
            )
    finally:
        conn.close()
    run_id, _manifest = decision_store.prepare_actual_run(state_db, house, temp)
    conn = decision_store.connect_state_db(state_db)
    try:
        with pytest.raises(RuntimeError, match="representative or managed variant"):
            house_review_move(
                conn, review_id=1, move_file_id=member,
                keep_file_id=rows[reference.name]["file_id"], classification="near_identical",
                queue_dir=temp / "trash_bin" / "queue", run_id=run_id,
            )
    finally:
        conn.close()


def test_recall_sweep_treats_a_short_file_as_nothing_to_recall(tmp_path):
    house, temp = tmp_path / 'house', tmp_path / 'temp'
    house.mkdir(); temp.mkdir()
    (house / '짧은 글 1-2.txt').write_text('짧은 본문', encoding='utf-8')
    (house / '긴 글 1-100.txt').write_text('\n'.join(_lines()), encoding='utf-8')
    index = tmp_path / 'file_index.json'; db = tmp_path / 'state.sqlite3'
    generate_file_list([str(house)], str(tmp_path / 'file_list.json'), str(index), state_db_path=str(db))
    args = duplicate_auditor.build_parser().parse_args([
        '--house', str(house), '--temp', str(temp), '--index', str(index), '--state-db', str(db),
        '--content-recall-sweep',
    ])
    result = duplicate_auditor.run_audit(args)
    assert 'content_recall_sweep_incomplete' not in result.stop_reasons
    assert 'content_recall_sweep_unavailable_files' not in result.coverage_reasons


def test_a_cached_pre_policy_ordered_result_for_normalized_equal_txt_is_strong(tmp_path):
    house, temp = tmp_path / 'house', tmp_path / 'temp'
    house.mkdir(); temp.mkdir()
    lines = _lines()
    (house / '같은본문 1-100.txt').write_text('\n'.join(lines), encoding='utf-8')
    (house / '같은본문 1-100 완.txt').write_text('\r\n'.join(lines), encoding='utf-8')   # same normalized text
    index = tmp_path / 'file_index.json'; db = tmp_path / 'state.sqlite3'
    generate_file_list([str(house)], str(tmp_path / 'file_list.json'), str(index), state_db_path=str(db))
    args = duplicate_auditor.build_parser().parse_args([
        '--house', str(house), '--temp', str(temp), '--index', str(index), '--state-db', str(db)])
    first = duplicate_auditor.run_audit(args)
    assert {r['classification'] for r in first.results} == {'text_equivalent'}
    with decision_store.connect_state_db(db) as c:   # as an older policy would have cached it
        c.execute("UPDATE pair_cache SET classification = 'ordered_body_match'")
    again = duplicate_auditor.run_audit(args)
    assert {r['classification'] for r in again.results} == {'text_equivalent'}
