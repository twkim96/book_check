import hashlib
import random
import sqlite3
import zipfile

import pytest

import content_map as cm
import policy_manifest
from text_preview import normalized_text_fingerprint


_SENTENCES = (
    "그는 조용히 문을 열고 복도로 나섰다.", "\"정말 그렇게 생각해?\"", "하늘이 갑자기 어두워졌다!",
    "그녀는 아무 말 없이 웃었다…", "「알겠어, 내일 보자」", "도대체 무엇을 원하는 거지?",
    "바람이 창문을 두드렸다.", "멀리서 종소리가 들려왔다.",
)


def _body(seed, sentences=3000):
    rng = random.Random(seed)
    return "\n".join(
        f"{rng.choice(_SENTENCES)} {rng.randint(0, 99999)}번째 장면이 이어졌다."
        for _ in range(sentences)
    )


def _map_from_text(text, raw_sha="0" * 64):
    chunker = cm.Chunker()
    chunker.feed("".join(text.split()))
    chunks = chunker.finish()
    return {"raw_sha256": raw_sha, "normalized_sha256": chunker.normalized_sha256,
            "normalized_length": chunker.length, "chunks": chunks}


def _write_epub(path, body):
    container = b"""<?xml version='1.0'?>
<container xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>
  <rootfiles><rootfile full-path='OEBPS/content.opf' media-type='application/oebps-package+xml'/></rootfiles>
</container>"""
    opf = b"""<?xml version='1.0' encoding='utf-8'?>
<package version='2.0' unique-identifier='BookId' xmlns='http://www.idpf.org/2007/opf'
 xmlns:dc='http://purl.org/dc/elements/1.1/'>
 <metadata><dc:identifier id='BookId'>urn:test</dc:identifier><dc:title>t</dc:title></metadata>
 <manifest><item id='a' href='a.xhtml' media-type='application/xhtml+xml'/>
  <item id='b' href='b.xhtml' media-type='application/xhtml+xml'/></manifest>
 <spine><itemref idref='a'/><itemref idref='b'/></spine>
</package>"""
    half = len(body) // 2
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        for name, part in (("a", body[:half]), ("b", body[half:])):
            paragraphs = "".join(f"<p>{line}</p>" for line in part.split("\n"))
            archive.writestr(f"OEBPS/{name}.xhtml",
                             f"<html><body>{paragraphs}</body></html>".encode("utf-8"))


def test_chunks_do_not_depend_on_how_the_stream_is_split():
    text = "".join(_body(1).split())
    whole = cm.Chunker()
    whole.feed(text)
    expected = whole.finish()
    rng = random.Random(7)
    for _ in range(5):
        cuts = sorted(rng.sample(range(1, len(text)), 40))
        chunker = cm.Chunker()
        for start, end in zip([0] + cuts, cuts + [len(text)]):
            chunker.feed(text[start:end])
        assert chunker.finish() == expected
    lengths = [n for _h, n in expected]
    assert sum(lengths) == len(text)
    assert min(lengths[:-1]) >= cm.MIN_CHUNK_CHARS and max(lengths) <= cm.MAX_CHUNK_CHARS


def test_text_without_sentence_ends_is_cut_at_the_maximum():
    chunker = cm.Chunker()
    chunker.feed("가" * (cm.MAX_CHUNK_CHARS * 2 + 10))
    assert [n for _h, n in chunker.finish()] == [cm.MAX_CHUNK_CHARS, cm.MAX_CHUNK_CHARS, 10]


def test_an_insertion_only_changes_nearby_chunks_and_shows_as_a_gap():
    base = _body(2)
    lines = base.split("\n")
    inserted = _body(99, sentences=200)
    edited = "\n".join(lines[:1500] + [inserted] + lines[1500:])
    left, right = _map_from_text(base), _map_from_text(edited)
    result = cm.compare_pair(left, right)
    # Everything of the original is still there, in order.
    assert result["forward"]["coverage_ppm"] >= 990_000
    assert result["forward"]["gap_count"] == 0
    # The insertion is one inner gap of the edited copy, not a tail.
    assert result["reverse"]["gap_count"] == 1
    gap_start, gap_chars = result["reverse"]["gaps"][0]
    assert 0 < gap_start and gap_start + gap_chars < right["normalized_length"]
    assert abs(gap_chars - len("".join(inserted.split()))) < 2 * cm.MAX_CHUNK_CHARS
    assert result["complementary"] is False


def test_mutually_incomplete_copies_are_complementary():
    first, middle, end, extra = (_body(seed, 800) for seed in (3, 4, 5, 6))
    left = _map_from_text("\n".join([first, middle, end]))
    right = _map_from_text("\n".join([first, end, extra]))
    result = cm.compare_pair(left, right)
    assert result["complementary"] is True
    assert result["forward"]["inner_gap_chars"] > 0       # left's middle is missing on the right
    assert result["reverse"]["gap_chars"] > 0              # right's extra is missing on the left


def test_reordered_body_is_not_counted_as_ordered_coverage():
    parts = [_body(seed, 500) for seed in (10, 11, 12, 13)]
    left = _map_from_text("\n".join(parts))
    right = _map_from_text("\n".join(parts[2:] + parts[:2]))
    result = cm.compare_maps(left, right)
    assert result["unordered_matches"] > 0
    assert result["coverage_ppm"] < 700_000


def test_txt_encodings_and_epub_of_one_body_give_the_same_map(tmp_path):
    body = _body(20, 1200)
    utf8 = tmp_path / "a.txt"
    utf8.write_text(body, encoding="utf-8")
    legacy = tmp_path / "b.txt"
    legacy.write_bytes(body.replace("「", "").replace("」", "").replace("…", "...").encode("cp949"))
    epub = tmp_path / "c.epub"
    _write_epub(epub, body)

    left = cm.build_txt_map(utf8, encoding="utf-8")
    fingerprint = normalized_text_fingerprint(utf8, "utf-8")
    assert left.normalized_sha256 == fingerprint["normalized_sha256"]
    assert left.raw_sha256 == hashlib.sha256(utf8.read_bytes()).hexdigest()
    book = cm.build_epub_map(epub)
    assert book.kind == "epub"
    assert book.normalized_sha256 == left.normalized_sha256
    assert book.chunks == left.chunks

    other = cm.build_txt_map(legacy, encoding="cp949")
    assert other.encoding == "cp949"
    as_map = lambda built: {"raw_sha256": built.raw_sha256, "normalized_sha256": built.normalized_sha256,
                            "normalized_length": built.normalized_length, "chunks": list(built.chunks)}
    assert cm.compare_maps(as_map(other), as_map(left))["coverage_ppm"] > 0


def test_build_refuses_a_file_whose_bytes_differ_from_the_fingerprint(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text(_body(21, 300), encoding="utf-8")
    with pytest.raises(cm.ContentMapError, match="raw sha"):
        cm.build_txt_map(path, encoding="utf-8", expected_raw_sha256="f" * 64)
    with pytest.raises(cm.ContentMapError, match="normalized sha"):
        cm.build_txt_map(path, encoding="utf-8", expected_normalized_sha256="f" * 64)


def _state_db(path, rows):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE files (file_id TEXT, canonical_path TEXT, active INTEGER, source TEXT,
                            current_fingerprint_id INTEGER);
        CREATE TABLE fingerprints (fingerprint_id INTEGER PRIMARY KEY, raw_sha256 TEXT,
                                   normalized_sha256 TEXT, encoding TEXT, status TEXT);
    """)
    for index, (file_path, fingerprint) in enumerate(rows, start=1):
        if fingerprint is not None:
            conn.execute("INSERT INTO fingerprints VALUES (?, ?, ?, ?, ?)", (index, *fingerprint))
        conn.execute("INSERT INTO files VALUES (?, ?, 1, 'house', ?)",
                     (f"f{index}", str(file_path), index if fingerprint is not None else None))
    conn.commit()
    conn.close()


def test_backfill_is_resumable_reads_only_and_records_failures(tmp_path):
    good = tmp_path / "good.txt"
    good.write_text(_body(30, 600), encoding="utf-8")
    copy = tmp_path / "copy.txt"
    copy.write_bytes(good.read_bytes())
    changed = tmp_path / "changed.txt"
    changed.write_text(_body(31, 600), encoding="utf-8")
    unfingerprinted = tmp_path / "new.txt"
    unfingerprinted.write_text(_body(32, 600), encoding="utf-8")
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF")
    fp = normalized_text_fingerprint(good, "utf-8")
    state = tmp_path / "state.sqlite3"
    _state_db(state, [
        (good, (fp["raw_sha256"], fp["normalized_sha256"], "utf-8", "ok")),
        (copy, (fp["raw_sha256"], fp["normalized_sha256"], "utf-8", "ok")),
        (changed, ("e" * 64, None, "utf-8", "ok")),
        (unfingerprinted, None),
        (pdf, ("d" * 64, None, None, "raw_only")),
    ])
    state_before = hashlib.sha256(state.read_bytes()).hexdigest()
    cache = tmp_path / "maps.sqlite3"

    stats = cm.backfill(state, cache)
    assert stats["targets"] == 3                     # the identical copy is mapped once
    assert stats["built"] == 2
    assert stats["failed"] == {"ContentMapError": 1}
    assert sum(stats["skipped_unsupported"].values()) == 1
    assert hashlib.sha256(state.read_bytes()).hexdigest() == state_before

    again = cm.backfill(state, cache)
    # The unfingerprinted file is recognised by its stat identity, not re-read.
    assert again["built"] == 0 and again["already_mapped"] == 2
    assert again["previously_failed"] == 1 and again["attempted"] == 0
    retried = cm.backfill(state, cache, retry_failed=True)
    assert retried["attempted"] == 1 and retried["failed"] == {"ContentMapError": 1}

    report = cm.coverage_report(state, cache)
    assert report["mapped"] == 2 and report["failures"] == {"ContentMapError": 1}

    conn = cm.connect_cache(cache)
    loaded = cm.load_map(conn, fp["raw_sha256"])
    assert loaded["normalized_sha256"] == fp["normalized_sha256"]
    conn.execute("UPDATE maps SET chunks_sha256 = ? WHERE raw_sha256 = ?", ("0" * 64, fp["raw_sha256"]))
    with pytest.raises(cm.ContentMapError, match="checksum"):
        cm.load_map(conn, fp["raw_sha256"])
    conn.close()


def test_recall_finds_shared_bodies_and_ignores_common_text(tmp_path):
    conn = cm.connect_cache(tmp_path / "maps.sqlite3")
    shared = _body(40, 1500)
    boilerplate = "".join(_body(41, 400).split())

    def store(sha, text):
        chunker = cm.Chunker()
        chunker.feed("".join(text.split()))
        return cm.store_map(conn, cm.BuiltMap(sha, "txt", "utf-8", chunker.normalized_sha256,
                                              chunker.length, tuple(chunker.finish()), 0))

    left = store("a" * 64, shared)
    right = store("b" * 64, _body(42, 300) + "\n" + shared)
    noise = [store(f"{index:064x}", _body(100 + index, 300) + boilerplate) for index in range(20)]
    conn.commit()
    pairs, stats = cm.recall_pairs(conn, max_document_frequency=16)
    found = {pair for pair, _count in pairs}
    assert (left, right) in found
    assert not any(a in noise and b in noise for a, b in found)
    assert stats["common_chunks"] > 0
    only_new, _ = cm.recall_pairs(conn, delta_map_ids={right})
    assert {pair for pair, _ in only_new} == {(left, right)}
    conn.close()


def test_policy_ids_are_stable_and_follow_component_versions(monkeypatch):
    first = policy_manifest.policy_manifest()
    assert first == policy_manifest.policy_manifest()
    assert first["release"] == "1.6.0"
    monkeypatch.setattr(cm, "CONTENT_MAP_VERSION", "content-map-test")
    changed = policy_manifest.policy_manifest()
    assert changed["detection_policy_id"] != first["detection_policy_id"]
    assert changed["policy_set_id"] != first["policy_set_id"]
    assert policy_manifest.judgment_major("sweep-1.0") == "sweep-1"
    assert policy_manifest.judgment_major("quarantine-cleanup-1.0") == "quarantine-cleanup-1"
    assert policy_manifest.judgment_major("quarantine-cleanup-1.1") == "quarantine-cleanup-1"


def test_copy_selection_revision_changes_judgment_without_invalidating_detection(monkeypatch):
    import copy_selection

    current = policy_manifest.policy_manifest()
    monkeypatch.setattr(copy_selection, "COPY_SELECTION_VERSION", "copy-selection-v2")
    previous = policy_manifest.policy_manifest()
    assert previous["detection_policy_id"] == current["detection_policy_id"]
    assert previous["policy_set_id"] != current["policy_set_id"]


# ---- content map v2 (external review 2026-12-01)

def _line_body(seed, lines):
    rng = random.Random(seed)
    return "\n".join("".join(rng.choice("가나다라마바사아자차카타파하고노도로모보소오조") for _ in range(80))
                     for _ in range(lines))


def test_text_without_sentence_ends_resynchronizes_after_an_early_insertion():
    body = _line_body(50, 2000)
    left, right = _map_from_text(body), _map_from_text("X\n" + body)
    result = cm.compare_pair(left, right)
    assert result["forward"]["coverage_ppm"] >= 990_000
    assert result["reverse"]["coverage_ppm"] >= 990_000


def test_txt_anchors_point_at_raw_lines_for_every_encoding(tmp_path):
    body = "제1화 시작\r\n" + _body(51, 400).replace("\n", "\r\n") + "\r\n제2화 다음\r\n" + _body(52, 400)
    for encoding, name in (("utf-8", "u.txt"), ("cp949", "c.txt"), ("utf-8-sig", "b.txt")):
        path = tmp_path / name
        data = body.replace("「", "").replace("」", "").replace("…", "...")
        path.write_bytes(data.encode(encoding))
        built = cm.build_txt_map(path, encoding=encoding)
        assert built.normalized_sha256 == normalized_text_fingerprint(path, encoding)["normalized_sha256"]
        raw = path.read_bytes()
        normalized = "".join(data.split()).lstrip("﻿")
        anchors = [cm._ANCHOR.unpack_from(built.features["anchors"], i)
                   for i in range(0, len(built.features["anchors"]), cm._ANCHOR.size)]
        assert len(anchors) >= built.normalized_length // cm.ANCHOR_EVERY_CHARS
        for norm_offset, raw_offset, line in anchors:
            assert raw_offset == 0 or raw[raw_offset - 1:raw_offset] == b"\n"
            line_text = raw[raw_offset:].split(b"\n", 1)[0].decode("utf-8" if encoding == "utf-8-sig" else encoding)
            token = "".join(line_text.lstrip("﻿").split())
            assert normalized[norm_offset:norm_offset + len(token)] == token
            assert raw[:raw_offset].count(b"\n") == line - 1
        assert [c[3] for c in built.features["chapters"]] == ["제1화 시작", "제2화 다음"]


def test_map_v2_keeps_its_chapter_profile_and_numbered_anchors(tmp_path):
    path = tmp_path / "chapter.txt"
    path.write_text("1. 번호가 붙은 문장\n제2화 제목\n", encoding="utf-8")
    built = cm.build_txt_map(path, encoding="utf-8")

    assert built.features["profile"] == "cmp-1e0b5f6a59011cb8"
    assert [chapter[3] for chapter in built.features["chapters"]] == [
        "1. 번호가 붙은 문장", "제2화 제목",
    ]


def test_damaged_text_reports_where_strict_decoding_failed(tmp_path):
    path = tmp_path / "bad.txt"
    good = _body(53, 50).encode("utf-8")
    path.write_bytes(good + b"\n\xff\xfe broken\n")
    with pytest.raises(cm.ContentMapError, match=rf"decode_error:utf-8:line \d+:byte {len(good) + 1}"):
        cm.build_txt_map(path, encoding="utf-8")


def test_epub_map_keeps_spine_ranges_and_member_checksums(tmp_path):
    body = _body(54, 600)
    path = tmp_path / "book.epub"
    _write_epub(path, body)
    built = cm.build_epub_map(path)
    epub = built.features["epub"]
    assert [item["href"] for item in epub["spine"]] == ["OEBPS/a.xhtml", "OEBPS/b.xhtml"]
    assert epub["spine"][0]["normalized_range"][0] == 0
    assert epub["spine"][-1]["normalized_range"][1] == built.normalized_length
    assert all(item["crc32"] is not None for item in epub["manifest"])
    conn = cm.connect_cache(tmp_path / "maps.sqlite3")
    cm.store_map(conn, built)
    stored = cm.load_features(conn, built.raw_sha256)
    assert stored["epub"]["spine"] == epub["spine"] and stored["profile"] == cm.PROFILE_ID
    conn.close()


def test_recall_counts_frequency_over_active_maps_and_short_bodies(tmp_path):
    conn = cm.connect_cache(tmp_path / "maps.sqlite3")
    shared = _body(55, 1200)

    def store(sha, text):
        chunker = cm.Chunker()
        chunker.feed("".join(text.split()))
        return cm.store_map(conn, cm.BuiltMap(sha, "txt", "utf-8", chunker.normalized_sha256,
                                              chunker.length, tuple(chunker.finish()), 0))

    left, right = store("a" * 64, shared), store("b" * 64, shared + _body(56, 50))
    retired = [store(f"{i:064x}", shared + _body(200 + i, 30)) for i in range(15)]
    conn.commit()
    everything, _ = cm.recall_pairs(conn)
    assert (left, right) not in {p for p, _ in everything}          # DF 17 hides it over the whole cache
    active, _ = cm.recall_pairs(conn, active_map_ids={left, right})
    assert (left, right) in {p for p, _ in active}
    short_a, short_b = store("c" * 64, "짧은 본문 한 줄. " * 60), store("d" * 64, "짧은 본문 한 줄. " * 60 + " ")
    conn.commit()
    assert (short_a, short_b) in cm.normalized_equal_pairs(conn, {short_a, short_b, left})
    found, _ = cm.recall_pairs(conn, active_map_ids={short_a, short_b})
    assert (short_a, short_b) in {p for p, _ in found}
    delta, _ = cm.recall_pairs(conn, active_map_ids={left, right, *retired}, delta_map_ids={right})
    assert all(right in pair for pair, _ in delta)
    conn.close()


def test_parallel_backfill_keeps_what_it_read_when_the_budget_stops(tmp_path):
    files = []
    for index in range(8):
        path = tmp_path / f"f{index}.txt"
        path.write_text(_body(300 + index, 300), encoding="utf-8")
        files.append(path)
    rows = []
    for path in files:
        fp = normalized_text_fingerprint(path, "utf-8")
        rows.append((path, (fp["raw_sha256"], fp["normalized_sha256"], "utf-8", "ok")))
    state = tmp_path / "state.sqlite3"
    _state_db(state, rows)
    cache = tmp_path / "maps.sqlite3"
    first = cm.backfill(state, cache, workers=2, max_read_bytes=1)
    assert first["stopped"] == "max_read_bytes"
    conn = cm.connect_cache(cache)
    stored = conn.execute("SELECT COUNT(*) FROM maps").fetchone()[0]
    conn.close()
    assert stored == first["built"] and first["read_bytes"] >= first["built"]
    second = cm.backfill(state, cache, workers=2)
    assert second["already_mapped"] == stored and first["built"] + second["built"] == 8
