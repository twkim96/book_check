import random
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from content_recall import ContentSketch, recall_signature_pairs


def sketch(text, size):
    result = ContentSketch()
    for start in range(0, len(text), size):
        result.feed(text[start:start + size])
    return result.signatures()


def body(seed, size=130000):
    rng = random.Random(seed)
    return "".join(rng.choices("abcdefghijklmnopqrstuvwxyz 가나다라마바사아자차카타파하漢字", k=size))


def test_streaming_invariance_after_normalization():
    text = unicodedata.normalize("NFC", "가 decomposed e\u0301 漢字 " + body(9, 20000))
    expected = sketch(text, len(text))
    assert len(expected) == 64
    assert expected == sketch(text, 1) == sketch(text, 63) == sketch(text, 113)
    assert not sketch("a" * 10000, 31)


def test_append_and_edit_recall_is_candidate_only():
    original = body(42)
    changed = original[:65000] + "새로운 문장입니다. " * 30 + original[65300:] + body(5, 10000)
    records = {"different title": {"normalized_length": len(changed), "signatures": sketch(changed, 997)},
               "original title": {"normalized_length": len(original), "signatures": sketch(original, 509)}}
    candidates, stats, stops = recall_signature_pairs(records)
    assert not stops and stats["candidate_count"] == 1
    left, right, evidence = candidates[0]
    assert (left, right) == ("different title", "original title")
    assert evidence["candidate_only"] is True and evidence["shared_count"] >= 3
    assert evidence["left_offset_span"] >= len(changed) // 5
    assert evidence["right_offset_span"] >= len(original) // 5


def sig(n, offset):
    return (f"{n:064x}", offset)


def test_common_and_preface_only_do_not_form_candidates():
    common = tuple(sig(i, i * 20000) for i in range(1, 4))
    records = {f"file{i:02}": {"normalized_length": 150000, "signatures": common}
               for i in range(17)}
    candidates, stats, stops = recall_signature_pairs(records)
    assert not candidates and not stops and stats["common_signatures"] == 3
    preface = tuple(sig(i, i * 100) for i in range(4, 10))
    records = {key: {"normalized_length": 150000, "signatures": preface} for key in ("a", "b")}
    assert recall_signature_pairs(records)[0] == []


def test_pair_limit_and_malformed_metadata():
    entries = (sig(1, 0), sig(2, 50000), sig(3, 100000), ("bad", 1),
               ("f" * 64, -1), ("e" * 64, 150000), None)
    records = {key: {"normalized_length": 150000, "signatures": entries}
               for key in ("c", "a", "b")}
    pairs, stats, stops = recall_signature_pairs(records, max_pairs=1)
    assert stops == ["max_pairs_exceeded"] and stats["pair_overflow"] == 1
    assert stats["invalid_signatures"] == 12 and stats["pair_count"] == 1
    assert pairs == []  # stopped before all signatures were joined
    pairs, stats, stops = recall_signature_pairs(records)
    assert not stops and [(a, b) for a, b, _ in pairs] == [("a", "b"), ("a", "c"), ("b", "c")]
    assert all(e["shared_count"] == 3 for _, _, e in pairs)
