"""Regressions for the 2026-12-01 Neon review of stage 3, merges and content maps."""
import json
import os
import random
import sqlite3
import zipfile

import pytest

import content_map
import decision_store
import duplicate_auditor
import library_management
import merge_candidates
import quarantine_cleanup
import quarantine_pipeline
import quarantine_review
import stage3_cleanup
import stage3_sweep
from quarantine_review import QuarantineReviewError
from test_merge_candidates import _house, _manifest, _review, _scene, _verdicts, _write
from test_stage3_cleanup import _apply, _batch, _map_file, _roots, _verdict
from test_stage3_sweep import _decide, _pair, _register, library  # noqa: F401  (fixture)


def _add_files(library, texts):
    """Register extra house files and map them; returns their ids."""
    ids = {}
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        for key, (rel, text) in texts.items():
            path = library["house"] / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            library["paths"][key] = path
            ids[key] = _register(conn, path)
    finally:
        conn.close()
    cache = content_map.connect_cache(library["cache"])
    for key in texts:
        content_map.store_map(cache, content_map.build_txt_map(library["paths"][key], encoding="utf-8"))
    cache.commit()
    cache.close()
    library["ids"].update(ids)
    return ids


# ---- content maps --------------------------------------------------------

def test_every_fingerprint_status_is_a_target_and_failures_are_unmappable(tmp_path):
    from test_content_map import _state_db

    good = tmp_path / "raw.txt"
    good.write_text(_scene("본문", 400), encoding="utf-8")
    bad = tmp_path / "bad.txt"
    bad.write_bytes(bytes(range(0x80, 0x100)) * 40)   # beyond any lossless reading
    state = tmp_path / "state.sqlite3"
    raw_sha = __import__("hashlib").sha256(good.read_bytes()).hexdigest()
    bad_sha = __import__("hashlib").sha256(bad.read_bytes()).hexdigest()
    _state_db(state, [(good, (raw_sha, None, None, "raw_only")), (bad, (bad_sha, None, None, "decode_lossy"))])
    stats = content_map.backfill(state, tmp_path / "maps.sqlite3")
    assert stats["targets"] == 2 and stats["built"] == 1
    conn = content_map.connect_cache(tmp_path / "maps.sqlite3", create=False)
    try:
        detail = conn.execute("SELECT detail FROM failures").fetchone()[0]
    finally:
        conn.close()
    assert "no strict encoding" in detail or "decode_error" in detail


def test_cr_only_text_gets_lines_anchors_and_chapter_marks(tmp_path):
    body = "\r".join(f"{n}화 제목\r" + "가나다라마바사 " * 40 for n in range(1, 30))
    path = tmp_path / "old_mac.txt"
    path.write_bytes(body.encode("utf-8"))
    built = content_map.build_txt_map(path, encoding="utf-8")
    from text_preview import normalized_text_fingerprint
    assert built.normalized_sha256 == normalized_text_fingerprint(path, "utf-8")["normalized_sha256"]
    assert len(built.features["chapters"]) == 29
    assert len(built.features["anchors"]) > content_map._ANCHOR.size


def test_epub_map_keeps_metadata_assets_and_missing_references(tmp_path):
    path = tmp_path / "book.epub"
    container = b"""<?xml version='1.0'?><container xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>
<rootfiles><rootfile full-path='OEBPS/content.opf' media-type='application/oebps-package+xml'/></rootfiles></container>"""
    opf = """<?xml version='1.0' encoding='utf-8'?><package version='2.0' unique-identifier='id'
xmlns='http://www.idpf.org/2007/opf' xmlns:dc='http://purl.org/dc/elements/1.1/'>
<metadata><dc:identifier id='id'>urn:x</dc:identifier><dc:title>제목</dc:title><dc:creator>작가</dc:creator></metadata>
<manifest><item id='a' href='a.xhtml' media-type='application/xhtml+xml'/><item id='i' href='img/p.jpg' media-type='image/jpeg'/></manifest>
<spine><itemref idref='a'/></spine></package>""".encode("utf-8")
    chapter = ("<html><head><title>1장 시작</title></head><body><img src='img/p.jpg'/><img src='img/gone.png'/>"
               + "<p>" + "본문 문장이다. " * 200 + "</p></body></html>").encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/a.xhtml", chapter)
        archive.writestr("OEBPS/img/p.jpg", b"\xff\xd8jpeg")
    epub = content_map.build_epub_map(path).features["epub"]
    assert epub["metadata"]["titles"] == ["제목"] and epub["metadata"]["creators"] == ["작가"]
    spine = epub["spine"][0]
    assert spine["title"] == "1장 시작"
    assert spine["assets"] == ["OEBPS/img/gone.png", "OEBPS/img/p.jpg"]
    assert spine["missing_assets"] == ["OEBPS/img/gone.png"] and epub["missing_asset_count"] == 1


def test_a_short_volume_inside_a_long_edition_is_always_recalled(tmp_path):
    conn = content_map.connect_cache(tmp_path / "maps.sqlite3")
    rng = random.Random(9)
    long_text = "".join(f"{rng.randint(0, 10**9)}번째 장면이 이어졌다. " for _ in range(30000))
    chunker = content_map.Chunker()
    chunker.feed(long_text)
    long_chunks = chunker.finish()
    long_id = content_map.store_map(conn, content_map.BuiltMap("a" * 64, "txt", "utf-8", chunker.normalized_sha256,
                                                               chunker.length, tuple(long_chunks), 0))
    missed = 0
    for trial in range(30):
        start = rng.randrange(0, len(long_chunks) - 10)
        piece = long_chunks[start:start + 6]
        short_id = content_map.store_map(conn, content_map.BuiltMap(
            f"{trial + 1:064x}", "txt", "utf-8", "n" * 64, sum(n for _h, n in piece), tuple(piece), 0))
        found, _ = content_map.recall_pairs(conn, active_map_ids={long_id, short_id}, delta_map_ids={short_id})
        missed += (min(long_id, short_id), max(long_id, short_id)) not in {p for p, _ in found}
    conn.close()
    assert missed == 0


def test_repeated_prologue_does_not_capture_the_body_match():
    rng = random.Random(3)
    body = "".join(f"{rng.randint(0, 10**9)}번째 문장이다. " for _ in range(6000))
    prologue = "".join(f"서장 {n}번째 문장이다. " for n in range(400))
    source = {"normalized_length": len(prologue + body), "normalized_sha256": "s", "raw_sha256": "s"}
    target = {"normalized_length": len(prologue * 2 + body), "normalized_sha256": "t", "raw_sha256": "t"}
    for side, text in ((source, prologue + body), (target, prologue + prologue + body)):
        chunker = content_map.Chunker()
        chunker.feed(text)
        side["chunks"] = chunker.finish()
    assert content_map.compare_maps(source, target)["coverage_ppm"] >= 990_000


def test_a_lightly_damaged_text_maps_the_way_its_fingerprint_read_it(tmp_path):
    from test_content_map import _state_db
    from text_preview import lossless_legacy_text_fingerprint

    body = _scene("손상", 400).encode("cp949")
    damaged = tmp_path / "damaged.txt"
    damaged.write_bytes(body[:3000] + b"\xc9\n" + body[3000:])     # one stray lead byte
    unfingerprinted = tmp_path / "new.txt"
    unfingerprinted.write_bytes(body[:5000] + b"\xc9\n" + body[5000:])
    legacy = lossless_legacy_text_fingerprint(damaged)
    assert legacy and legacy["encoding"] == "cp949"
    state = tmp_path / "state.sqlite3"
    _state_db(state, [(damaged, (legacy["raw_sha256"], legacy["normalized_sha256"], "lossless:cp949",
                                 "lossless_legacy_text")), (unfingerprinted, None)])
    stats = content_map.backfill(state, tmp_path / "maps.sqlite3")
    assert stats["built"] == 2 and not stats["failed"], stats
    conn = content_map.connect_cache(tmp_path / "maps.sqlite3", create=False)
    try:
        loaded = content_map.load_map(conn, legacy["raw_sha256"])
        features = content_map.load_features(conn, legacy["raw_sha256"])
    finally:
        conn.close()
    assert loaded["encoding"] == "lossless:cp949"
    assert features["damage"]["count"] == 1 and features["anchors"]


def test_a_damaged_chapter_heading_is_stored_and_a_bad_map_does_not_stop_the_run(tmp_path, monkeypatch):
    from test_content_map import _state_db

    lines = [f"{n}화 제목\n" + _scene(f"회{n}", 20) for n in range(1, 40)]
    raw = "".join(lines).encode("cp949")
    raw = raw.replace("5화 제목".encode("cp949"), "5화 제목".encode("cp949") + b"\xc9", 1)
    damaged = tmp_path / "damaged.txt"
    damaged.write_bytes(raw)
    other = tmp_path / "other.txt"
    other.write_text(_scene("다른", 400), encoding="utf-8")
    third = tmp_path / "third.txt"
    third.write_text(_scene("셋째", 400), encoding="utf-8")
    state = tmp_path / "state.sqlite3"
    _state_db(state, [(damaged, None), (other, None), (third, None)])
    real = content_map.store_map

    def failing(conn, built):
        if built.raw_sha256 == __import__("hashlib").sha256(third.read_bytes()).hexdigest():
            raise ValueError("cannot serialize")
        return real(conn, built)

    monkeypatch.setattr(content_map, "store_map", failing)
    stats = content_map.backfill(state, tmp_path / "maps.sqlite3")
    assert stats["built"] == 2 and stats["failed"] == {"store_error": 1}, stats
    conn = content_map.connect_cache(tmp_path / "maps.sqlite3", create=False)
    try:
        sha = __import__("hashlib").sha256(raw).hexdigest()
        chapters = content_map.load_features(conn, sha)["chapters"]
    finally:
        conn.close()
    assert any("\ufffd" in mark[3] for mark in chapters)


def test_a_utf16_text_with_an_odd_trailing_byte_maps(tmp_path):
    from text_preview import lossless_legacy_text_fingerprint

    path = tmp_path / "odd.txt"
    path.write_bytes(b"\xff\xfe" + _scene("유니", 400).encode("utf-16-le") + b"\x41")
    legacy = lossless_legacy_text_fingerprint(path)
    assert legacy and legacy["encoding"] == "utf-16-le"
    built = content_map.build_txt_map(path, encoding="lossless:utf-16-le",
                                      expected_raw_sha256=legacy["raw_sha256"],
                                      expected_normalized_sha256=legacy["normalized_sha256"])
    assert built.features["damage"]["count"] == 1


def test_an_in_archive_dot_dot_href_maps_tolerantly_and_stays_strict_for_proof(tmp_path):
    from mutation_io import inspect_epub_spine_text

    path = tmp_path / "dotdot.epub"
    container = (b"<?xml version='1.0'?><container xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>"
                 b"<rootfiles><rootfile full-path='OEBPS/content.opf' "
                 b"media-type='application/oebps-package+xml'/></rootfiles></container>")
    opf = ("<?xml version='1.0' encoding='utf-8'?><package version='2.0' unique-identifier='id' "
           "xmlns='http://www.idpf.org/2007/opf' xmlns:dc='http://purl.org/dc/elements/1.1/'>"
           "<metadata><dc:identifier id='id'>urn:x</dc:identifier></metadata><manifest>"
           "<item id='a' href='Text/../a.xhtml' media-type='application/xhtml+xml'/>"
           "<item id='x' href='../../outside.xhtml' media-type='application/xhtml+xml'/></manifest>"
           "<spine><itemref idref='a'/></spine></package>").encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/a.xhtml", ("<html><body><p>" + "본문 문장이다. " * 300
                                           + "</p></body></html>").encode("utf-8"))
    with pytest.raises(RuntimeError, match="escapes"):
        inspect_epub_spine_text(path)
    epub = content_map.build_epub_map(path).features["epub"]
    assert [item["href"] for item in epub["spine"]] == ["OEBPS/a.xhtml"]
    assert sorted(p["resolved"] or "" for p in epub["problems"]) == ["", "OEBPS/a.xhtml"]


def test_a_broken_epub_package_maps_with_its_problems_but_never_proves(tmp_path):
    from mutation_io import inspect_epub_spine_text

    path = tmp_path / "broken.epub"
    container = (b"<?xml version='1.0'?><container xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>"
                 b"<rootfiles><rootfile full-path='OEBPS/content.opf' "
                 b"media-type='application/oebps-package+xml'/></rootfiles></container>")
    opf = ("<?xml version='1.0' encoding='utf-8'?><package version='2.0' unique-identifier='id' "
           "xmlns='http://www.idpf.org/2007/opf' xmlns:dc='http://purl.org/dc/elements/1.1/'>"
           "<metadata><dc:identifier id='id'>urn:x</dc:identifier></metadata><manifest>"
           "<item id='c' href='cover.xhtml' media-type='application/xhtml+xml'/>"
           "<item id='a' href='a.xhtml' media-type='application/xhtml+xml'/>"
           "<item id='a' href='dup.xhtml' media-type='application/xhtml+xml'/></manifest>"
           "<spine><itemref idref='c'/><itemref idref='a'/></spine></package>").encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/a.xhtml", ("<html><body><p>" + "본문 문장이다. " * 300
                                           + "</p></body></html>").encode("utf-8"))
    with pytest.raises(RuntimeError):
        inspect_epub_spine_text(path)            # duplicate proof stays strict
    epub = content_map.build_epub_map(path).features["epub"]
    assert [item["href"] for item in epub["spine"]] == ["OEBPS/a.xhtml"]
    assert {p["kind"] for p in epub["problems"]} == {"manifest_id", "spine_member_missing"}
    assert epub["problem_count"] == 2


def test_cache_opens_read_only_and_reporting_never_creates_it(tmp_path):
    from test_content_map import _state_db

    state = tmp_path / "state.sqlite3"
    _state_db(state, [])
    missing = tmp_path / "nowhere" / "maps.sqlite3"
    assert content_map.coverage_report(state, missing)["cache_exists"] is False
    assert not missing.exists()
    with pytest.raises(content_map.ContentMapError):
        content_map.connect_cache(missing, create=False)
    content_map.backfill(state, tmp_path / "new" / "dir" / "maps.sqlite3")   # parent made before the lock
    conn = content_map.connect_cache(tmp_path / "new" / "dir" / "maps.sqlite3", create=False)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO meta(key, value) VALUES ('x', 'y')")
    conn.close()


def test_auditor_reads_only_the_cache_beside_its_state_db_and_survives_a_bad_one(tmp_path):
    state = tmp_path / "rehearsal" / "state.sqlite3"
    assert duplicate_auditor.content_map_cache_for(state) == tmp_path / "rehearsal" / "content_maps.sqlite3"
    bad = tmp_path / "rehearsal" / "content_maps.sqlite3"
    bad.parent.mkdir()
    bad.write_bytes(b"not a database")
    assert duplicate_auditor._content_map_shas(["a" * 64], bad) == {}
    pairs, stats = duplicate_auditor._content_map_recall([], {}, bad)
    assert pairs == []


# ---- sweep classification ----------------------------------------------------

def test_a_copy_with_a_unique_epilogue_is_never_automatic(library):
    base = library["paths"]["orig"].read_text(encoding="utf-8")
    _add_files(library, {"epilogue": ("작품 1-400 외전포함.txt", base + _scene("에필로그", 120))})
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    pair = _pair(report, library["ids"], "orig", "epilogue")
    assert pair["category"] == "needs_ai" and "unique_passage" in pair["reasons"]


def test_a_misnamed_identical_copy_is_read_by_the_ai(library):
    base = library["paths"]["orig"].read_text(encoding="utf-8")
    _add_files(library, {"misnamed": ("엉뚱한작품 1-999 완결.txt", base)})
    pair = _pair(stage3_sweep.sweep_report(library["state_db"], library["cache"]), library["ids"], "orig", "misnamed")
    assert pair["category"] == "needs_ai" and "title_independent" in pair["reasons"]


def test_a_long_series_pairs_only_compatible_coordinates(library):
    texts = {f"v{n}": (f"긴시리즈/긴시리즈 {n}권.txt", _scene(f"권{n}", 30)) for n in range(1, 70)}
    texts["v5b"] = ("긴시리즈/긴시리즈 5권 (1).txt", _scene("권5", 30))
    ids = _add_files(library, texts)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"], max_title_group=64)
    assert report["coverage"]["title_group_overflow"] == 0
    series = {p for p in ((e["left_file_id"], e["right_file_id"]) for e in report["pairs"])
              if set(p) <= set(ids.values())}
    assert series == {tuple(sorted((ids["v5"], ids["v5b"])))}


# ---- sweep plan and apply ---------------------------------------------------------

def test_a_keep_chain_converges_on_the_top_keep(library, tmp_path):
    roots = _roots(library)
    lines = _scene("연재", 4000).splitlines(keepends=True)
    ids = _add_files(library, {"f1": ("연재/연재 1-100.txt", "".join(lines[:1500])),
                               "f2": ("연재/연재 1-200.txt", "".join(lines[:2700])),
                               "f3": ("연재/연재 1-300.txt", "".join(lines))})
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    entries = [_verdict(_pair(report, ids, a, b), "one_copy_ok", ids[b])
               for a, b in (("f1", "f2"), ("f1", "f3"), ("f2", "f3"))]
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"], _batch(tmp_path, report, entries),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    keeps = {e["discard_file_id"]: e["keep_file_id"] for e in plan["quarantine"]}
    assert keeps.get(ids["f1"]) == ids["f3"] and keeps.get(ids["f2"]) == ids["f3"]
    assert not [b for b in plan["blocked"] if {b["left_file_id"], b["right_file_id"]} & set(ids.values())]


def test_an_unexecuted_verdict_is_carried_into_the_next_batch(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    stage3_cleanup.assess(library["state_db"], library["cache"],
                          _batch(tmp_path, report, [_verdict(longer, "one_copy_ok", ids["longer"])], "a.json"),
                          **roots)
    again = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    assert _pair(again, ids, "orig", "longer")["category"] == "approved_pending"
    result = stage3_cleanup.assess(library["state_db"], library["cache"], _batch(tmp_path, again, [], "b.json"),
                                   **roots)
    assert result["carried_count"] == 1
    plan = stage3_cleanup.build_plan(library["state_db"], result["batch_id"], **roots)
    assert ids["orig"] in {e["discard_file_id"] for e in plan["quarantine"]}


def test_quarantines_run_in_batches_with_one_backup(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    _map_file(library, "unmapped")
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    entries = [_verdict(p, "one_copy_ok", ids["longer"]) for p in report["pairs"]
               if p["category"] in ("needs_ai", "auto_one_copy") and ids["longer"] in (p["left_file_id"], p["right_file_id"])]
    entries += [_verdict(p, "human_needed") for p in report["pairs"] if p["category"] in ("needs_ai", "auto_one_copy")
                and ids["longer"] not in (p["left_file_id"], p["right_file_id"])]
    before = set((library["state_db"].parent / "backups").glob("*")) if (library["state_db"].parent / "backups").exists() else set()
    _batch_id, summary = _apply(library, roots, tmp_path, report, entries, "batched")
    assert summary["status"] == "succeeded" and summary["done"]["quarantined"] >= 2
    made = {p.name for p in set((library["state_db"].parent / "backups").glob("*")) - before}
    assert len([n for n in made if "user_quarantine_batch" in n]) == 1
    assert not [n for n in made if n.startswith("before_user_quarantine") and "batch" not in n]


def test_a_keep_of_another_quarantine_is_not_moved_out(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    preview = library_management.quarantine_preview(
        library["state_db"], temp_dir=roots["temp_dir"], source_file_id=ids["other_volume"], keep_file_id=ids["orig"])
    library_management.apply_quarantine(
        library["state_db"], index_path=tmp_path / "index.json", source_file_id=ids["other_volume"],
        keep_file_id=ids["orig"], confirm_count=1, confirm_plan_sha256=preview["plan_sha256"], **roots)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"],
                                     _batch(tmp_path, report, [_verdict(longer, "one_copy_ok", ids["longer"])]),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    assert any("keep_of_unresolved_quarantine" in b["reasons"] and ids["orig"] in (b["left_file_id"], b["right_file_id"])
               for b in plan["blocked"])


def test_a_pre_patch_relation_is_cancelled_then_the_copy_is_quarantined(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        legacy = _decide(conn, ids, "orig", "longer", "distinct_work")
        with decision_store.transaction(conn):
            conn.execute("UPDATE settings SET value = ? WHERE key = ?",
                         (json.dumps({"decision_id": legacy, "operation_id": 0}), quarantine_pipeline.CUTOFF_SETTING))
    finally:
        conn.close()
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"],
                                     _batch(tmp_path, report, [_verdict(longer, "one_copy_ok", ids["longer"])]),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    assert [c["decision_id"] for c in plan["cancel_decisions"]] == [legacy]
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    summary = stage3_cleanup.apply(library["state_db"], path, index_path=tmp_path / "i.json",
                                   confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert summary["status"] == "succeeded", summary
    assert not library["paths"]["orig"].exists()
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        assert conn.execute("SELECT active FROM decisions WHERE decision_id = ?", (legacy,)).fetchone()[0] == 0
    finally:
        conn.close()


def test_a_sweep_quarantine_is_purged_by_stage2_without_another_read(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    _batch_id, summary = _apply(library, roots, tmp_path, report,
                                [_verdict(longer, "one_copy_ok", ids["longer"])], "s")
    assert summary["status"] == "succeeded"
    queue = quarantine_review.queue_report(library["state_db"])
    item = [i for i in queue["items"] if i["discard"]["file_id"] == ids["orig"]][0]
    assert item["category"] == "approved_cleared"
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        row = conn.execute("SELECT last_assessment_id FROM quarantine_items WHERE operation_id = ?",
                           (item["operation_id"],)).fetchone()
        assert row[0] == longer_assessment(conn, ids)
    finally:
        conn.close()
    batch = tmp_path / "stage2.json"
    batch.write_text(json.dumps({"kind": "quarantine_assessments", "assessments": []}), encoding="utf-8")
    stage2 = quarantine_cleanup.assess(library["state_db"], batch, **roots)
    plan = quarantine_cleanup.build_plan(library["state_db"], stage2["batch_id"], house_dir=roots["house_dir"],
                                         include_cleared=True)
    assert item["operation_id"] in {e["operation_id"] for e in plan["purge"]}


def longer_assessment(conn, ids):
    left, right = sorted((ids["orig"], ids["longer"]))
    return conn.execute("SELECT assessment_id FROM ai_assessments WHERE subject_kind = 'file_pair' "
                        "AND left_file_id = ? AND right_file_id = ?", (left, right)).fetchone()[0]


def test_human_needed_requires_a_question_and_choices(library, tmp_path):
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    pair = _pair(report, library["ids"], "orig", "longer")
    entry = _verdict(pair, "human_needed")
    entry.pop("question")
    with pytest.raises(QuarantineReviewError, match="question"):
        stage3_cleanup.assess(library["state_db"], library["cache"], _batch(tmp_path, report, [entry]), **roots)


def test_pair_packet_reads_utf16_text(library):
    ids = _add_files(library, {})
    for key, name in (("u16a", "유니코드 1-10.txt"), ("u16b", "유니코드 1-10 사본.txt")):
        path = library["house"] / name
        path.write_bytes(("﻿" + _scene("유니", 3000)).encode("utf-16-le"))
        conn = decision_store.connect_state_db(library["state_db"])
        try:
            ids[key] = _register(conn, path)
        finally:
            conn.close()
        cache = content_map.connect_cache(library["cache"])
        content_map.store_map(cache, content_map.build_txt_map(path, encoding="utf-16-le"))
        cache.commit()
        cache.close()
    packet = stage3_sweep.pair_packet(library["state_db"], library["cache"], ids["u16a"], ids["u16b"])
    assert packet["reading"]["left"]["encoding"].startswith("utf-16")


# ---- relations and stage 2 ---------------------------------------------------

def test_relation_preview_refuses_what_the_executor_would_refuse(library):
    ids = library["ids"]
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        _decide(conn, ids, "left_half", "right_half", "distinct_work")
        _decide(conn, ids, "left_half", "orig", "distinct_work")   # no longer an isolated pair
    finally:
        conn.close()
    preview = library_management.relationship_preview(
        library["state_db"], left_file_id=ids["left_half"], right_file_id=ids["right_half"],
        verdict="same_work_distinct_variant")
    assert "correction_not_isolated" in preview["blocked_reasons"]


def test_stage2_reports_needs_review_from_a_managed_step(tmp_path, monkeypatch):
    from test_quarantine_cleanup import _assess, _plan, _setup

    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {ops["old_keep"]: "one_copy_ok"})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    real = library_management.apply_purge

    def flagged(*args, **kwargs):
        out = real(*args, **kwargs)
        return {**out, "_job_state": "needs_review", "_job_message": "index_refresh_failed"}

    monkeypatch.setattr(library_management, "apply_purge", flagged)
    summary = quarantine_cleanup.apply(state_db, path, house_dir=house, temp_dir=temp,
                                       index_path=tmp_path / "i.json", confirm_count=plan["action_count"],
                                       confirm_plan_sha256=plan["plan_sha256"])
    assert summary["status"] == "needs_review" and summary["problems"]


# ---- merges ---------------------------------------------------------------------

def test_a_common_line_near_the_end_does_not_hide_the_rest(tmp_path):
    # A greedy jump to the separator's late occurrence would lose the whole
    # body after it (a gap far over the revision limit). The moved separator
    # itself is a small out-of-place difference: a revision since 2026-12-04.
    body = _scene("본문", 500)
    candidate = body + "......\n"
    original = body.splitlines(keepends=True)
    original.insert(1, "......\n")
    cov = merge_candidates._coverage("".join(original), candidate)
    assert cov["missing_lines"] == 0 and cov["revision_chars"] == len("......")


def test_disposable_afterword_lets_the_old_copy_go(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    afterword = "작가 후기입니다. 읽어 주셔서 감사합니다.\n" * 3
    fx = _house(tmp_path, {"base": ("작품.txt", a + c + e), "donor": ("작품 a.txt", a + b + e + afterword)})
    _verdicts(fx, "base", ["donor"])
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[len(a), len(a + b)]])])), fx["private"])
    first = len((a + b + e).splitlines()) + 1
    review = _write(fx["private"] / "r.json", {
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
        "reason": "경계 확인", "disposable_spans": [{"file_id": fx["ids"]["donor"], "raw_sha256": fx["shas"]["donor"],
                                                  "lines": [first, first + 2], "kind": "afterword", "reason": "후기"}]})
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], review, temp_dir=fx["temp"])
    assert {e["file_id"] for e in plan["quarantine"]} == {fx["ids"]["base"], fx["ids"]["donor"]}


def test_overlapping_ranges_join_with_one_explicit_line_break(tmp_path):
    lines = _scene("연재", 900).splitlines(keepends=True)
    base_text = "".join(lines[:600]).rstrip("\n")
    donor_text = "".join(lines[400:])
    fx = _house(tmp_path, {"base": ("연재 1-300.txt", base_text), "donor": ("연재 200-500.txt", donor_text)})
    _verdicts(fx, "base", ["donor"])
    start = len("".join(lines[400:600]))
    manifest = _manifest(fx, "base", [(len(base_text), "donor", [[start, len(donor_text)]])])
    with pytest.raises(QuarantineReviewError, match="join_newline"):
        merge_candidates.build(fx["state_db"], _write(fx["private"] / "m1.json", manifest), fx["private"])
    manifest["insertions"][0]["join_newline"] = True
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m2.json", manifest), fx["private"])
    assert open(report["candidate_path"], encoding="utf-8").read() == "".join(lines)


def test_a_span_without_a_final_newline_cannot_be_followed_by_another(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    fx = _house(tmp_path, {"base": ("작품.txt", a + c + e), "donor": ("작품 a.txt", a + b.rstrip("\n"))})
    end = len(a + b.rstrip("\n"))
    manifest = _manifest(fx, "base", [(len(a), "donor", [[len(a), end]])])
    with pytest.raises(QuarantineReviewError, match="without a newline"):
        merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", manifest), fx["private"])


def test_a_person_s_distinct_work_between_sources_blocks_the_merge(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    fx = _house(tmp_path, {"base": ("작품.txt", a + c + e), "donor": ("작품 a.txt", a + b + e)})
    _verdicts(fx, "base", ["donor"])
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[len(a), len(a + b)]])])), fx["private"])
    conn = decision_store.connect_state_db(fx["state_db"])
    try:
        fps = dict(conn.execute("SELECT file_id, current_fingerprint_id FROM files").fetchall())
        with decision_store.transaction(conn):
            review_id = conn.execute(
                "INSERT INTO review_items(candidate_file_id, reference_file_id, left_fingerprint_id, "
                "right_fingerprint_id, classification, evidence_json) VALUES (?,?,?,?, 'longer_unresolved', '{}')",
                (fx["ids"]["base"], fx["ids"]["donor"], fps[fx["ids"]["base"]], fps[fx["ids"]["donor"]])).lastrowid
        decision_store.apply_decision(conn, review_id=review_id, candidate_file_id=fx["ids"]["base"],
                                      reference_file_id=fx["ids"]["donor"], verdict="distinct_work")
    finally:
        conn.close()
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], _review(fx, report), temp_dir=fx["temp"])
    assert "human_relation_between_sources" in plan["blocked_reasons"]
