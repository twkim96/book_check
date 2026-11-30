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
    only_new, _ = cm.recall_pairs(conn, map_ids={right})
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
