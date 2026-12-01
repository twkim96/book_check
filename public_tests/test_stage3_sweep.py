import hashlib
import json
import zipfile

import pytest

import content_map
import decision_store
import quarantine_pipeline
import quarantine_review
import stage3_sweep
from dedup_mutations import _ensure_intake_fingerprint, _file_state


def _register(conn, path):
    with decision_store.transaction(conn):
        row = decision_store.reconcile_file_metadata(conn, path, source="house")
    _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
    return row["file_id"]


def _scene(seed, lines):
    return "".join(f"{seed} 장면의 {n}번째 문장은 고유하게 이어진다. 값은 {n * 7919 % 10007}이다.\n"
                   for n in range(lines))


def _write_epub(path, body):
    container = b"""<?xml version='1.0'?>
<container xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>
  <rootfiles><rootfile full-path='OEBPS/content.opf' media-type='application/oebps-package+xml'/></rootfiles>
</container>"""
    opf = b"""<?xml version='1.0' encoding='utf-8'?>
<package version='2.0' unique-identifier='BookId' xmlns='http://www.idpf.org/2007/opf'
 xmlns:dc='http://purl.org/dc/elements/1.1/'>
 <metadata><dc:identifier id='BookId'>urn:test</dc:identifier><dc:title>t</dc:title></metadata>
 <manifest><item id='a' href='a.xhtml' media-type='application/xhtml+xml'/></manifest>
 <spine><itemref idref='a'/></spine>
</package>"""
    paragraphs = "".join(f"<p>{line}</p>" for line in body.splitlines())
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/a.xhtml", f"<html><body>{paragraphs}</body></html>".encode("utf-8"))


@pytest.fixture
def library(tmp_path):
    house = tmp_path / "house"
    house.mkdir()
    base = _scene("본편", 3500)
    lines = base.splitlines(keepends=True)
    part1, part2, part3, part4 = (_scene(name, 600) for name in ("가", "나", "다", "라"))
    texts = {
        "orig": ("작품 1-400.txt", base),
        "copy": ("작품 1-400 사본.txt", base.replace("값은 1이다", "값은 하나이다")),
        "longer": ("작품 1-400 증보.txt", "".join(lines[:700]) + _scene("추가", 300) + "".join(lines[700:])),
        "other_volume": ("작품 2권.txt", _scene("이권", 1500)),
        "left_half": ("첫째 이름.txt", part1 + part2 + part3),
        "right_half": ("전혀 다른 이름.txt", part1 + part3 + part4),
        "unmapped": ("작품 1-400 미검사.txt", base + _scene("끝", 10)),
    }
    paths = {}
    for key, (name, body) in texts.items():
        paths[key] = house / name
        paths[key].write_text(body, encoding="utf-8")
    paths["epub"] = house / "작품 1-400.epub"
    _write_epub(paths["epub"], base)
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        ids = {key: _register(conn, path) for key, path in paths.items()}
    finally:
        conn.close()
    cache = tmp_path / "maps.sqlite3"
    cache_conn = content_map.connect_cache(cache)
    for key, path in paths.items():
        if key == "unmapped":
            continue
        built = (content_map.build_epub_map(path) if path.suffix == ".epub"
                 else content_map.build_txt_map(path, encoding="utf-8"))
        content_map.store_map(cache_conn, built)
    cache_conn.commit()
    cache_conn.close()
    return {"state_db": state_db, "cache": cache, "ids": ids, "paths": paths, "house": house}


def _pair(report, ids, a, b):
    left, right = sorted((ids[a], ids[b]))
    found = [p for p in report["pairs"] if (p["left_file_id"], p["right_file_id"]) == (left, right)]
    return found[0] if found else None


def test_sweep_classifies_pairs_from_maps_without_writing(library):
    db_before = hashlib.sha256(library["state_db"].read_bytes()).hexdigest()
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    assert hashlib.sha256(library["state_db"].read_bytes()).hexdigest() == db_before
    ids = library["ids"]

    same = _pair(report, ids, "orig", "copy")
    assert same["category"] == "auto_one_copy" and same["sources"] == ["content", "title"]

    longer = _pair(report, ids, "orig", "longer")
    assert longer["category"] == "needs_ai" and "containment" in longer["reasons"]
    assert longer["maps"]["right_inner_gap_chars"] > 0 or longer["maps"]["left_inner_gap_chars"] > 0

    halves = _pair(report, ids, "left_half", "right_half")
    assert halves["sources"] == ["content"]
    assert halves["category"] == "needs_ai"
    assert {"complementary", "title_independent"} <= set(halves["reasons"])

    assert _pair(report, ids, "orig", "other_volume")["category"] == "no_relation"
    assert _pair(report, ids, "orig", "epub")["category"] == "format_preserved"
    missing = _pair(report, ids, "orig", "unmapped")
    assert missing["category"] == "blocked" and missing["reasons"] == ["map_missing:" + (
        "left" if ids["unmapped"] < ids["orig"] else "right")]

    assert report["coverage"]["unmapped_files"] == 1
    assert report["counts"]["auto_one_copy"] >= 1 and report["counts"]["needs_ai"] >= 2
    # Pairs sharing a file form one component for the AI to read together.
    assert longer["component"] == same["component"]
    assert report["policy"]["release"] == "1.6.0"
    again = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    assert again["inventory_sha256"] == report["inventory_sha256"]


def _decide(conn, ids, a, b, verdict):
    fps = dict(conn.execute("SELECT file_id, current_fingerprint_id FROM files").fetchall())
    with decision_store.transaction(conn):
        review = conn.execute(
            "INSERT INTO review_items(candidate_file_id, reference_file_id, left_fingerprint_id, "
            "right_fingerprint_id, classification, evidence_json) "
            "VALUES (?,?,?,?, 'longer_unresolved', '{}')",
            (ids[a], ids[b], fps[ids[a]], fps[ids[b]])).lastrowid
    return decision_store.apply_decision(conn, review_id=review, candidate_file_id=ids[a],
                                         reference_file_id=ids[b], verdict=verdict)


def test_post_cutoff_human_decisions_win_and_pre_cutoff_ones_are_rejudged(library):
    ids = library["ids"]
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        legacy = _decide(conn, ids, "orig", "longer", "distinct_work")
        with decision_store.transaction(conn):
            conn.execute("UPDATE settings SET value = ? WHERE key = ?",
                         (json.dumps({"decision_id": legacy, "operation_id": 0}),
                          quarantine_pipeline.CUTOFF_SETTING))
        _decide(conn, ids, "left_half", "right_half", "distinct_work")
    finally:
        conn.close()
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    human = _pair(report, ids, "left_half", "right_half")
    assert human["category"] == "human_decided"
    rejudged = _pair(report, ids, "orig", "longer")
    assert rejudged["category"] == "needs_ai"
    assert {"legacy_relation", "legacy_rejudge"} <= set(rejudged["reasons"])
    assert "legacy_decision" in rejudged["sources"]


def test_a_valid_file_pair_verdict_is_reused_until_the_bytes_change(library):
    ids = library["ids"]
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    target = _pair(report, ids, "orig", "longer")
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        with decision_store.transaction(conn):
            batch = quarantine_pipeline.create_batch(
                conn, kind="periodic_sweep", tool_version="test", policy_version="sweep-1.0")
            quarantine_pipeline.insert_assessment(
                conn, batch_id=batch, subject_kind="file_pair",
                left_file_id=target["left_file_id"], right_file_id=target["right_file_id"],
                left_raw_sha256=target["left_raw_sha256"], right_raw_sha256=target["right_raw_sha256"],
                verdict="one_copy_ok", reason="test", read_ranges=[], policy_version="sweep-1.0",
                tool_version="test")
    finally:
        conn.close()
    reused = _pair(stage3_sweep.sweep_report(library["state_db"], library["cache"]), ids, "orig", "longer")
    # Not read again; both copies are still in the house, so the verdict is
    # carried into the next plan rather than hidden (review finding).
    assert reused["category"] == "approved_pending" and reused["verdict"] == "one_copy_ok"


def test_pair_packet_locates_gaps_from_the_maps(library):
    ids = library["ids"]
    packet = stage3_sweep.pair_packet(library["state_db"], library["cache"], ids["orig"], ids["longer"])
    excerpts = packet["reading"]["gap_excerpts"]
    assert excerpts and all(e["side"] in ("left", "right") for e in excerpts)
    assert any("추가 장면" in e["text"] for e in excerpts)
    library["paths"]["longer"].write_text("바뀐 내용\n", encoding="utf-8")
    with pytest.raises(quarantine_review.QuarantineReviewError, match="changed"):
        stage3_sweep.pair_packet(library["state_db"], library["cache"], ids["orig"], ids["longer"])


def test_cli_sweep_summary_and_no_overwrite(library, tmp_path, capsys):
    output = tmp_path / "sweep.json"
    assert quarantine_review.main(["--db", str(library["state_db"]), "sweep", "--cache",
                                   str(library["cache"]), "--summary", "--output", str(output)]) == 0
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert "pairs" not in summary and summary["kind"] == "stage3_sweep_inventory"
    with pytest.raises(FileExistsError):
        quarantine_review.main(["--db", str(library["state_db"]), "sweep", "--cache",
                                str(library["cache"]), "--output", str(output)])
