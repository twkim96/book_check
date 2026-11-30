import json
import os
from pathlib import Path

import decision_store
import duplicate_auditor
import library_catalog
import mutation_io
from dedup_episode_relation import classify_dedup_coordinate_relation
from deduplicator import _ordered_body_direction, clean_duplicates
from scanner import generate_file_list
from text_preview import (
    _BoundedSequenceMatcher,
    _bounded_character_coverage,
    NormalizationDeferred,
    NormalizedLineSequence,
    ReadBudget,
    analyze_text_file,
    ordered_body_coverage,
    read_normalized_line_sequence,
)
from mutation_io import inspect_ordered_text


def _lines(count=5_000, changed=None):
    changed = set(changed or ())
    return "".join(
        (
            f"{number:05d} 수정된 고유 합성 문장과 사건 전개입니다.\n"
            if number in changed
            else f"{number:05d} 원본의 고유 합성 문장과 사건 전개입니다.\n"
        )
        for number in range(count)
    )


def _punctuation_body(changed=False):
    return "\n".join(
        f"{number:05d} " + "서로 다른 사건을 기록하는 충분히 긴 합성 본문입니다." * 16
        + ("▸" if changed and number % 3 == 0 else "?")
        for number in range(1_000)
    )


def test_punctuation_only_edits_use_same_proof_in_auditor_and_mutation(tmp_path):
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성문자비교 1-100 完.txt", _punctuation_body()
    )
    incoming = temp / "합성문자비교 1-100 完 [배포].txt"
    incoming.write_text(_punctuation_body(changed=True), encoding="utf-8")
    proof = inspect_ordered_text(incoming, existing)
    assert proof.coverage.method == "bounded_character_v1"
    assert proof.coverage.coverage_ppm >= 999_000
    assert proof.source_normalized_sha256 != proof.target_normalized_sha256

    summary = _run(house, temp, state_db, index)

    _assert_ordered_quarantine(summary, temp)
    assert existing.exists() and not incoming.exists()
    assert (temp / "trash_bin" / "ordered_body_duplicates" / incoming.name).exists()


def test_character_fallback_recovers_bounded_line_graph_overflow(tmp_path):
    lines = []
    for number in range(900):
        lines.append(f"고유{number:04d}" + "합성 사건의 구체적인 서술 문장입니다." * 16)
        lines.extend([f"반복{number:04d}"] * 24)
    source, target = tmp_path / "a.txt", tmp_path / "b.txt"
    source.write_text("\n".join(lines), encoding="utf-8")
    lines[0] += "!"
    target.write_text("\n".join(lines), encoding="utf-8")
    proof = inspect_ordered_text(source, target)
    assert proof.coverage.method == "bounded_character_v1"
    assert proof.coverage.max_unmatched_chars <= 1


def test_character_fallback_does_not_prove_repeated_boilerplate(tmp_path):
    source, target = tmp_path / "a.txt", tmp_path / "b.txt"
    source.write_text(("상용 문구만 반복하는 텍스트\n" * 20_000) + "원본 결말", encoding="utf-8")
    target.write_text(("상용 문구만 반복하는 텍스트\n" * 20_000) + "다른 결말", encoding="utf-8")
    left = read_normalized_line_sequence(source, "utf-8")
    right = read_normalized_line_sequence(target, "utf-8")
    assert _bounded_character_coverage(left, right) is None


def test_character_fallback_rejects_missing_passage_even_at_high_coverage(tmp_path):
    source, target = tmp_path / "a.txt", tmp_path / "b.txt"
    body = _punctuation_body()
    source.write_text(body, encoding="utf-8")
    target.write_text(body.replace("00500 ", "새로운내용" * 60 + "00500 "), encoding="utf-8")
    left = read_normalized_line_sequence(source, "utf-8")
    right = read_normalized_line_sequence(target, "utf-8")
    assert _bounded_character_coverage(left, right) is None


def test_character_alignment_stops_recursive_reordering_cost():
    import pytest

    source = [f"unique-{i}" for i in range(2_000)]
    target = [source[i ^ 1] for i in range(len(source))]
    matcher = _BoundedSequenceMatcher(
        None, source, target, autojunk=True, work_budget=[20_000],
    )
    with pytest.raises(NormalizationDeferred, match="search budget exceeded"):
        matcher.get_opcodes()


def _prepare_managed_reference(tmp_path, name, body, *, extra_house_files=None):
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    house.mkdir()
    temp.mkdir()
    reference = house / name
    reference.write_text(body, encoding="utf-8")
    for extra_name, extra_body in extra_house_files or ():
        (house / extra_name).write_text(extra_body, encoding="utf-8")
    state_db = tmp_path / "state.sqlite3"
    index = tmp_path / "file_index.json"
    generate_file_list(
        [str(house)], str(tmp_path / "file_list.json"), str(index),
        state_db_path=str(state_db),
    )
    conn = decision_store.connect_state_db(state_db)
    row = conn.execute(
        "SELECT * FROM files WHERE canonical_path = ?", (str(reference),)
    ).fetchone()
    analysis = analyze_text_file(
        reference, budget=ReadBudget(max_bytes=10_000_000)
    )
    with decision_store.transaction(conn):
        anchor_state, anchor_hash = decision_store.prepare_fingerprint_anchor_payload(
            conn, analysis.front_anchor, analysis.tail_anchor
        )
        fingerprint_id = conn.execute(
            """
            INSERT INTO fingerprints(
                file_id, canonical_path, size, mtime_ns, normalizer_version,
                fingerprint_version, raw_sha256, normalized_sha256,
                normalized_length, encoding, status, anchors_json,
                anchor_payload_state, anchor_payload_hash
            ) VALUES (?, ?, ?, ?, 'public-test', '1', ?, ?, ?, ?, ?, '{}', ?, ?)
            """,
            (
                row["file_id"], str(reference), analysis.size, analysis.mtime_ns,
                analysis.raw_sha256, analysis.normalized_sha256,
                analysis.normalized_length, analysis.encoding, analysis.status,
                anchor_state, anchor_hash,
            ),
        ).lastrowid
        decision_store.store_fingerprint_anchor_payload(
            conn, fingerprint_id, analysis.front_anchor, analysis.tail_anchor
        )
        work_id = conn.execute(
            "INSERT INTO works(display_title) VALUES ('합성 작품')"
        ).lastrowid
        variant_id = conn.execute(
            "INSERT INTO variants(work_bucket_id, variant_kind) VALUES (?, 'base')",
            (work_id,),
        ).lastrowid
        conn.execute(
            """
            UPDATE files SET current_fingerprint_id = ?, variant_id = ?,
                assignment_state = 'managed', assignment_origin = 'human_decision',
                protected = 1 WHERE file_id = ?
            """,
            (fingerprint_id, variant_id, row["file_id"]),
        )
        conn.execute(
            "INSERT INTO representatives(variant_id, file_id) VALUES (?, ?)",
            (variant_id, row["file_id"]),
        )
    backup = tmp_path / "before.sqlite3"
    decision_store.backup_state_db(conn, backup)
    decision_store.issue_actual_run_token(
        conn, str(backup), house_dir=house, temp_dir=temp
    )
    conn.close()
    generate_file_list(
        [str(house)], str(tmp_path / "file_list.json"), str(index),
        state_db_path=str(state_db),
    )
    return house, temp, state_db, index, reference


def _run(house, temp, state_db, index):
    return clean_duplicates(
        house_dir=str(house), temp_dir=str(temp), dry_run=False,
        index_path=str(index), rescan=True, move_suspects=True,
        delete_exact=True, include_temp=True, audit_suspects=True,
        update_index_after_run=False, state_db_path=str(state_db),
        require_state_db=True,
    )


def _assert_ordered_quarantine(summary, temp):
    assert summary["ordered_body_quarantine_count"] == 1
    assert summary["warning_count"] == 0
    report = json.loads(Path(summary["report_path"]).read_text(encoding="utf-8"))
    [record] = [
        item for item in report["suspect_move_records"]
        if item["status"] == "ordered_duplicate"
    ]
    evidence = record["ordered_body_evidence"]
    assert evidence["coverage_ppm"] >= 950_000
    quarantine_root = temp / "trash_bin" / "ordered_body_duplicates"
    assert os.path.commonpath((record["dest_path"], str(quarantine_root))) == str(
        quarantine_root
    )
    return record


def test_side_story_total_is_equal_without_relabeling_main_episodes():
    relation = classify_dedup_coordinate_relation(
        "판타지소설 1-150.txt",
        "판타지소설 1-130 외전 1-20.txt",
    )

    assert relation.mode == "side_aggregate_equivalent"
    assert relation.preferred_side is None
    assert relation.left.total_count == relation.right.total_count == 150
    assert relation.right.primary_end == 130
    assert relation.right.side_count == 20


def test_explicit_side_aggregate_and_epilogue_ranges_keep_main_coordinates():
    aggregate = classify_dedup_coordinate_relation(
        "판타지소설 1-450화 + 외전5.txt",
        "판타지소설 1-450화 외전 1-5화.txt",
    )
    epilogue = classify_dedup_coordinate_relation(
        "판타지소설 1-450화 에필로그 1-5화.txt",
        "판타지소설 1-450화.txt",
    )

    assert aggregate.mode == "same_coordinates"
    assert aggregate.left.primary_end == aggregate.right.primary_end == 450
    assert aggregate.left.side_ranges == aggregate.right.side_ranges == ((1, 5),)
    assert epilogue.preferred_side == "left"
    assert epilogue.left.primary_end == epilogue.right.primary_end == 450
    assert epilogue.left.side_ranges == ((1, 5),)


def test_episode_and_volume_are_candidates_without_numeric_conversion():
    relation = classify_dedup_coordinate_relation(
        "판타지소설 1-150화.txt",
        "판타지소설 1-9권.txt",
    )

    assert relation.mode == "cross_unit_edition"
    assert relation.preferred_side is None
    assert relation.left.unit == "화" and relation.right.unit == "권"
    assert relation.left.total_count == 150
    assert relation.right.total_count == 9


def test_author_bracket_after_range_does_not_hide_dedup_coordinates():
    relation = classify_dedup_coordinate_relation(
        "판타지소설 1-150화 [작가A].txt",
        "판타지소설 1-150화 완결.txt",
    )

    assert relation.mode == "same_coordinates"
    assert relation.left.primary_end == relation.right.primary_end == 150


def test_ordered_match_graph_is_bounded_before_node_allocation():
    tokens = tuple(
        f"반복군-{group}" for group in range(1_000) for _ in range(23)
    )
    sequence = NormalizedLineSequence(
        path="synthetic.txt", size=1, mtime_ns=1, dev=1, ino=1, ctime_ns=1,
        lines=tokens, weights=tuple(1 for _ in tokens),
        total_chars=len(tokens), read_bytes=1,
    )

    try:
        ordered_body_coverage(sequence, sequence)
    except NormalizationDeferred as exc:
        assert "safe node budget" in str(exc)
    else:
        raise AssertionError("oversized ordered-match graph was not rejected")


def test_pinned_revalidation_short_circuits_exact_normalized_large_graph(tmp_path):
    tokens = [
        f"{index:03d} 반복은 제한 안이지만 서로 구분되는 충분히 긴 본문 문장"
        for index in range(123)
        for _ in range(64)
    ]
    source = tmp_path / "source.txt"
    target = tmp_path / "target.txt"
    source.write_text("\n".join(tokens), encoding="utf-8")
    target.write_text(" \n".join(tokens) + " \n", encoding="utf-8")

    proof = inspect_ordered_text(source, target)

    assert proof.source_file_evidence.sha256 != proof.target_file_evidence.sha256
    assert proof.source_normalized_sha256 == proof.target_normalized_sha256
    assert proof.source_normalized_length == proof.target_normalized_length
    assert proof.coverage.coverage_ppm == 1_000_000
    assert proof.coverage.max_unmatched_chars == 0


def test_ordered_quarantine_has_a_readonly_catalog_category(tmp_path):
    temp = tmp_path / "temp"
    quarantined = temp / "trash_bin" / "ordered_body_duplicates" / "격리본.txt"
    quarantined.parent.mkdir(parents=True)
    quarantined.write_text("복구 가능", encoding="utf-8")

    # Current contract (library UI): the state DB is required (fail closed)
    # and automatic final-quarantine folders are "resolved", so they are
    # listed for audience="all", not in the default human inbox.
    state_db = tmp_path / "state.sqlite3"
    decision_store.initialize_state_db(state_db).close()
    assert library_catalog.review_queue_listing(
        state_db, temp, category="ordered_body_duplicates",
    )["total_visible"] == 0
    listing = library_catalog.review_queue_listing(
        state_db,
        temp,
        category="ordered_body_duplicates",
        audience="all",
    )

    assert listing["total_visible"] == 1
    assert listing["items"][0]["path"] == str(quarantined.resolve())
    assert listing["items"][0]["physical_state"] == "quarantined"


def test_same_coordinate_96_percent_body_uses_choose_keep_and_final_quarantine(tmp_path):
    base = _lines()
    changed = _lines(changed=range(0, 5_000, 25))
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "합성동일 1-150화.txt", base
    )
    incoming = temp / "합성동일 1-150화 완결.txt"
    incoming.write_text(changed, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert not old.exists() and not incoming.exists()
    assert (house / incoming.name).exists()
    assert record["coordinate_mode"] == "same_coordinates"


def test_ordered_cleanup_keeps_ingested_file_when_ctime_changes_during_quarantine(tmp_path, monkeypatch):
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "합성동일 1-150화.txt", _lines()
    )
    incoming = temp / "합성동일 1-150화 완결.txt"
    incoming.write_text(_lines(changed=range(0, 5_000, 25)), encoding="utf-8")
    expected = incoming.read_bytes()
    keep = house / incoming.name
    copy = mutation_io.copy_no_clobber
    touched = []

    def copy_then_metadata(source, *args, **kwargs):
        copied = copy(source, *args, **kwargs)
        if Path(source) == old:
            keep.chmod(0o600)
            keep.chmod(0o700)
            touched.append(keep)
        return copied

    monkeypatch.setattr(mutation_io, "copy_no_clobber", copy_then_metadata)
    summary = _run(house, temp, state_db, index)
    record = _assert_ordered_quarantine(summary, temp)
    assert touched == [keep]
    assert not old.exists() and not incoming.exists()
    assert keep.read_bytes() == expected
    assert Path(record["dest_path"]).read_text(encoding="utf-8") == _lines()
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        assert not decision_store.doctor_issues(conn)
    finally:
        conn.close()


def test_ordered_cleanup_uses_same_normalized_range_as_auditor(tmp_path):
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "합성표기[1~11권](완).txt", _lines()
    )
    incoming = temp / "합성표기[1_11권](완).txt"
    incoming.write_text(
        _lines() + "추가 후기의 고유한 합성 문장입니다.\n" * 50,
        encoding="utf-8",
    )
    expected = incoming.read_bytes()
    summary = _run(house, temp, state_db, index)
    record = _assert_ordered_quarantine(summary, temp)
    assert not old.exists() and not incoming.exists()
    assert Path(record["keep"]["path"]).read_bytes() == expected
    assert Path(record["dest_path"]).read_text(encoding="utf-8") == _lines()


def test_same_coordinate_keeps_larger_body_even_below_five_percent_length_gap(tmp_path):
    shorter = _lines()
    longer = shorter + "".join(
        f"추가된 본문 {number:03d}의 고유한 사건 전개입니다.\n"
        for number in range(100)
    )
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "합성길이 1-150화.txt", shorter
    )
    incoming = temp / "합성길이 1-150화 완결.txt"
    incoming.write_text(longer, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert not old.exists() and not incoming.exists()
    assert (house / incoming.name).read_text(encoding="utf-8") == longer
    assert record["coordinate_mode"] == "same_coordinates"


def test_same_coordinate_quarantines_shorter_incoming_against_larger_house(tmp_path):
    shorter = _lines()
    longer = shorter + "".join(
        f"하우스에만 있는 추가 본문 {number:03d}입니다.\n"
        for number in range(100)
    )
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성역길이 1-150화.txt", longer
    )
    incoming = temp / "합성역길이 1-150화 완결.txt"
    incoming.write_text(shorter, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert existing.read_text(encoding="utf-8") == longer
    assert not incoming.exists()
    assert record["coordinate_mode"] == "same_coordinates"


def test_exact_95_percent_boundary_is_inclusive(tmp_path):
    base = _lines()
    changed = _lines(changed=range(0, 5_000, 20))
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "합성경계포함 1-150화.txt", base
    )
    incoming = temp / "합성경계포함 1-150화 완결.txt"
    incoming.write_text(changed, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert not old.exists() and (house / incoming.name).exists()
    assert record["ordered_body_evidence"]["coverage_ppm"] == 950_000


def test_side_story_aggregate_96_percent_stays_at_original_paths(tmp_path):
    base = _lines()
    changed = _lines(changed=range(0, 5_000, 25))
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성판타지 1-150화.txt", base
    )
    incoming = temp / "합성판타지 1-130화 외전 1-20화.txt"
    incoming.write_text(changed, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    assert existing.exists() and incoming.exists()
    assert summary["ordered_body_quarantine_count"] == 0
    assert summary["warning_count"] == 0


def test_same_format_same_start_compilations_use_95_percent_body_proof(tmp_path):
    shorter = _lines()
    longer = _lines(count=7_500, changed=range(0, 5_000, 25))
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "판타지소설 1-100.txt", shorter
    )
    incoming = temp / "판타지소설 1-130.txt"
    incoming.write_text(longer, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert not old.exists() and (house / incoming.name).exists()
    assert record["coordinate_mode"] == "contained_coordinates"
    assert record["ordered_body_evidence"]["coverage_ppm"] >= 950_000


def test_main_plus_side_story_aggregate_replaces_contained_base(tmp_path):
    shorter = _lines()
    aggregate = _lines(count=6_500, changed=range(0, 5_000, 25))
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "판타지소설 1-100.txt", shorter
    )
    incoming = temp / "판타지소설 1-100 외전 1-30.txt"
    incoming.write_text(aggregate, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert not old.exists() and (house / incoming.name).exists()
    assert record["coordinate_mode"] == "contained_coordinates"
    assert record["ordered_body_evidence"]["coverage_ppm"] >= 950_000


def test_nested_96_percent_body_keeps_wider_declared_coverage(tmp_path):
    shorter = _lines()
    longer = _lines(count=7_500, changed=range(0, 5_000, 25))
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "합성중첩 1-100화.txt", shorter
    )
    incoming = temp / "합성중첩 1-150화 완결.txt"
    incoming.write_text(longer, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert not old.exists() and not incoming.exists()
    assert (house / incoming.name).exists()
    assert record["coordinate_mode"] == "contained_coordinates"


def test_reverse_nested_96_percent_body_quarantines_shorter_incoming(tmp_path):
    longer = _lines(count=7_500)
    shorter = _lines(changed=range(0, 5_000, 25))
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성역중첩 1-150화 완결.txt", longer
    )
    incoming = temp / "합성역중첩 1-100화.txt"
    incoming.write_text(shorter, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert existing.exists() and not incoming.exists()
    assert record["coordinate_mode"] == "contained_coordinates"


def test_full_house_run_quarantines_existing_nested_duplicate(tmp_path):
    shorter = _lines()
    longer = _lines(count=7_500, changed=range(0, 5_000, 25))
    longer_name = "합성기존전수 1-150화 완결.txt"
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path,
        "합성기존전수 1-100화.txt",
        shorter,
        extra_house_files=[(longer_name, longer)],
    )

    summary = _run(house, temp, state_db, index)

    record = _assert_ordered_quarantine(summary, temp)
    assert not old.exists() and (house / longer_name).exists()
    assert record["coordinate_mode"] == "contained_coordinates"


def test_same_run_ingested_keep_is_not_reprocessed_by_second_relation(tmp_path):
    incoming_body = _lines()
    first_body = _lines(changed=range(0, 5_000, 30))
    second_body = _lines(changed=range(1, 5_000, 30))
    second_name = "합성다중 1~150화 [작가].txt"
    house, temp, state_db, index, first = _prepare_managed_reference(
        tmp_path,
        "합성다중 1-150화 [작가].txt",
        first_body,
        extra_house_files=[(second_name, second_body)],
    )
    incoming = temp / "합성다중 1-150화 완결.txt"
    incoming.write_text(incoming_body, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    adopted = house / incoming.name
    assert summary["ordered_body_quarantine_count"] == 1
    assert adopted.read_text(encoding="utf-8") == incoming_body
    assert not incoming.exists()
    assert not first.exists()
    assert (house / second_name).read_text(encoding="utf-8") == second_body

    conn = decision_store.connect_state_db(state_db)
    try:
        ingest = conn.execute(
            """
            SELECT operation_id, state FROM operations
            WHERE action = 'house_ingest' AND dest_path = ?
            ORDER BY operation_id DESC LIMIT 1
            """,
            (str(adopted),),
        ).fetchone()
        assert ingest is not None and ingest["state"] == "committed"
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_episode_to_volume_96_percent_stays_at_original_paths(tmp_path):
    base = _lines()
    changed = _lines(changed=range(0, 5_000, 25))
    house, temp, state_db, index, old = _prepare_managed_reference(
        tmp_path, "합성단행 1-150화.txt", base
    )
    incoming = temp / "합성단행 1-9권 완결.txt"
    incoming.write_text(changed, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    assert old.exists() and incoming.exists()
    assert summary["ordered_body_quarantine_count"] == 0
    assert summary["warning_count"] == 0


def test_distributed_match_below_95_percent_is_not_auto_quarantined(tmp_path):
    base = _lines()
    changed = _lines(changed=range(0, 5_000, 16))
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성경계 1-150화.txt", base
    )
    incoming = temp / "합성경계 1-150화 완결.txt"
    incoming.write_text(changed, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    assert existing.exists() and not incoming.exists()
    assert (temp / "trash_bin" / "warning" / incoming.name).exists()
    assert summary["ordered_body_quarantine_count"] == 0
    assert summary["warning_count"] == 1


def test_large_contiguous_rewrite_stays_out_of_auto_quarantine(tmp_path):
    base = _lines()
    changed = _lines(changed=range(2_000, 2_200))
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성개정 1-150화.txt", base
    )
    incoming = temp / "합성개정 1-150화 완결.txt"
    incoming.write_text(changed, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    assert existing.exists() and not incoming.exists()
    assert (temp / "trash_bin" / "warning" / incoming.name).exists()
    assert summary["ordered_body_quarantine_count"] == 0
    assert summary["warning_count"] == 1


def test_explicit_author_conflict_blocks_ordered_body_automation(tmp_path):
    base = _lines()
    changed = _lines(changed=range(0, 5_000, 25))
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성작가 1-150화 [작가A].txt", base
    )
    incoming = temp / "합성작가 1-150화 완결 [작가B].txt"
    incoming.write_text(changed, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    assert existing.exists()
    assert summary["ordered_body_quarantine_count"] == 0


def test_missing_author_does_not_block_ordered_body_automation(tmp_path):
    base = _lines()
    changed = _lines(changed=range(0, 5_000, 25))
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성작가누락 1-150화 [작가A].txt", base
    )
    incoming = temp / "합성작가누락 1-150화 완결.txt"
    incoming.write_text(changed, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    _assert_ordered_quarantine(summary, temp)
    assert not existing.exists() and (house / incoming.name).exists()


def test_managed_distinct_variants_veto_even_a_proven_body_match():
    shared = {
        "ext": ".txt", "core_title": "합성판본보존", "author": None,
        "source": "house", "mutation_eligible": True, "span_ambiguous": False,
        "assignment_state": "managed", "representative": True,
        "protected": True, "unit": "화", "effective_max": 150,
        "complete": True, "char_count": 500_000,
    }
    left = {
        **shared, "path": "/house/left.txt", "name": "합성판본보존 1-150화.txt",
        "variant_id": 1, "work_bucket_id": 10,
    }
    right = {
        **shared, "path": "/house/right.txt", "name": "합성판본보존 1-150화 완결.txt",
        "variant_id": 2, "work_bucket_id": 10,
    }

    assert _ordered_body_direction({
        "classification": "ordered_body_match", "left": left, "right": right,
    }) is None


def test_unchanged_ordered_pair_reuses_pair_cache_without_body_reads(tmp_path):
    base = _lines()
    changed = _lines(changed=range(0, 5_000, 25))
    house, temp, state_db, index, _ = _prepare_managed_reference(
        tmp_path, "합성캐시 1-150화.txt", base
    )
    (temp / "합성캐시 1-150화 완결.txt").write_text(changed, encoding="utf-8")
    argv = [
        "--index", str(index), "--house", str(house), "--temp", str(temp),
        "--state-db", str(state_db), "--max-read-bytes", "1GiB",
    ]

    first = duplicate_auditor.run_audit(
        duplicate_auditor.build_parser().parse_args(argv)
    )
    second = duplicate_auditor.run_audit(
        duplicate_auditor.build_parser().parse_args(argv)
    )

    assert first.results[0]["classification"] == "ordered_body_match"
    assert first.stats["ordered_body_cache_peak_items"] == 2
    assert first.stats["ordered_body_cache_peak_bytes"] > 0
    assert first.stats["ordered_body_cache_evictions"] == 2
    assert first.stats["ordered_body_cache_final_items"] == 0
    assert first.stats["ordered_body_cache_final_bytes"] == 0
    assert first.stats["audit_peak_rss_bytes"] > 0
    assert second.results[0]["classification"] == "ordered_body_match"
    assert second.stats["pair_cache_hits"] == 1
    assert second.stats["actual_read_bytes"] == 0



def test_identical_sibling_volume_text_is_not_strong_quarantined(tmp_path):
    body = _lines()
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성형제 1권.txt", body
    )
    incoming = temp / "합성형제 2권.txt"
    # Same normalized text, different bytes: a strong (not raw-exact) match.
    incoming.write_bytes(body.replace("\n", "\r\n").encode("utf-8"))

    summary = _run(house, temp, state_db, index)

    assert incoming.is_file(), "an explicit sibling volume is never auto-quarantined"
    assert summary.get("strong_equivalent_quarantine_count", 0) == 0
    assert existing.is_file()


def test_normalized_equal_text_stays_a_strong_match(tmp_path):
    body = _lines()
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성동일 1-150화.txt", body
    )
    incoming = temp / "합성동일 1-150화 완.txt"
    incoming.write_bytes(body.replace("\n", "\r\n").encode("utf-8"))

    summary = _run(house, temp, state_db, index)

    # The strong path keeps the established managed representative.
    assert summary["ordered_body_quarantine_count"] == 0
    assert existing.read_text(encoding="utf-8") == body
    assert not incoming.exists()


def test_coordinate_relations_respect_parts_side_stories_and_units():
    unrelated = [
        ("작품 1부 1권.txt", "작품 2부 1권.txt"),
        ("작품 1부 1-100 완.txt", "작품 2부 1-150 완.txt"),
        ("작품 외전 1-10화.txt", "작품 1-100화.txt"),
        ("작품 1-100화 외전 1-10화.txt", "작품 1-100화 외전 11-25화.txt"),
        ("작품 1-100화 외전 1-10화.txt", "작품 1-120화.txt"),
        ("작품 1115 시즌4 완.txt", "작품 1-1200권.txt"),
    ]
    for left, right in unrelated:
        assert classify_dedup_coordinate_relation(left, right) is None, (left, right)
    nested = classify_dedup_coordinate_relation("작품 1-100화 외전 1-10화.txt", "작품 1-150화 외전 1-20화.txt")
    assert (nested.mode, nested.preferred_side) == ("contained_coordinates", "right")


def test_a_copy_missing_a_middle_chapter_never_displaces_the_house_copy(tmp_path):
    base = _lines()
    tail = "".join(f"{n:05d} 추가 회차 고유 본문 문장입니다.\n" for n in range(5_000, 6_500))
    lines = base.splitlines(keepends=True)
    incoming_body = "".join(lines[:2_000] + lines[2_120:]) + tail
    house, temp, state_db, index, existing = _prepare_managed_reference(
        tmp_path, "합성누락 1-100화.txt", base
    )
    conn = decision_store.connect_state_db(state_db)
    try:   # a plain, unmanaged house copy
        with decision_store.transaction(conn):
            conn.execute("DELETE FROM representatives")
            conn.execute("UPDATE files SET variant_id = NULL, assignment_state = 'unassigned', assignment_origin = NULL, protected = 0")
    finally:
        conn.close()
    incoming = temp / "합성누락 1-150화.txt"
    incoming.write_text(incoming_body, encoding="utf-8")

    summary = _run(house, temp, state_db, index)

    assert existing.read_text(encoding="utf-8") == base, "the complete house copy stays"
    assert not (house / incoming.name).exists(), "the copy missing a chapter is not adopted"


def test_text_readers_never_read_through_a_symlink(tmp_path):
    from text_preview import read_text_edges

    target = tmp_path / "outside 1-3.txt"
    target.write_text("본문\n" * 2000, encoding="utf-8")
    link = tmp_path / "temp link 1-3.txt"
    link.symlink_to(target)
    # The link itself is tiny: a size cap checked on it would let the target through.
    analysis = analyze_text_file(link, budget=ReadBudget(max_bytes=10_000_000), max_file_bytes=100)
    assert analysis.error == "not_regular" and analysis.read_bytes == 0
    edges = read_text_edges(link)
    assert edges.front == "" and edges.read_bytes == 0


def test_special_coordinate_profiles_keep_the_general_boundaries():
    from dedup_episode_relation import classify_dedup_coordinate_relation

    # A side-story-only file is not a subset of a season total.
    assert classify_dedup_coordinate_relation(
        "테스트 작품 200 시즌1.txt", "테스트 작품 외전 1-50화.txt") is None
    # The wider aggregate must cover the side stories the other declares.
    assert classify_dedup_coordinate_relation(
        "테스트 작품 100+외전5.txt", "테스트 작품 1-100화 외전 6-8화.txt") is None
    relation = classify_dedup_coordinate_relation("테스트 작품 100+외전5.txt", "테스트 작품 1-100화.txt")
    assert (relation.mode, relation.preferred_side) == ("aggregate_suffix_contained", "left")
    # Different parts never relate, and a larger total alone is not wider.
    assert classify_dedup_coordinate_relation("작품 120＋10 완 1부.txt", "작품 120＋20 완 2부.txt") is None
    assert classify_dedup_coordinate_relation("작품 120＋외전20 완.txt", "작품 120＋10 완.txt") is None


def test_hash_and_preview_helpers_refuse_a_symlink(tmp_path):
    from deduplicator import calculate_hash
    from text_preview import count_text_chars, read_text_preview

    target = tmp_path / "outside 1-3.txt"
    target.write_text("바깥 본문", encoding="utf-8")
    link = tmp_path / "link 1-3.txt"
    link.symlink_to(target)
    assert calculate_hash(str(link)) is None
    assert calculate_hash(str(target)) is not None
    preview = read_text_preview(str(link))
    assert "바깥 본문" not in str(preview)
    loop = tmp_path / "loop 1-3.txt"
    loop.symlink_to(loop)
    assert analyze_text_file(loop, budget=ReadBudget(max_bytes=10_000)).error == "not_regular"
