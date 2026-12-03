import os
import re

from text_preview import (
    ReadBudget,
    analyze_text_file,
    extract_position_anchors,
    iter_normalized_text,
    strip_whitespace,
)


def test_strip_whitespace_matches_the_regex_for_every_code_point():
    # Persisted fingerprints hash this normalization, so the fast form must
    # remove exactly the characters ``\s`` removes.
    whitespace = re.compile(r"\s+")
    every = "".join(chr(code) for code in range(0x110000))
    assert strip_whitespace(every) == whitespace.sub("", every)
    sample = "  가 나\t다\r\n라　마 바 사\x1c아﻿자  "
    assert strip_whitespace(sample) == whitespace.sub("", sample)


def _body(path, lines):
    path.write_text(
        "\n".join(f"{index:05d}번째 줄 본문 문장입니다 가나다라" for index in range(lines)),
        encoding="utf-8",
    )
    return path


def test_position_anchors_stop_reading_after_the_last_window(tmp_path):
    path = _body(tmp_path / "body.txt", 6000)
    analysis = analyze_text_file(str(path))
    full = "".join(iter_normalized_text(str(path), analysis.encoding))
    length = len(full)
    anchor_chars = 400
    positions = {"third": length // 3, "two_thirds": (length * 2) // 3}

    budget = ReadBudget()
    anchors = extract_position_anchors(
        str(path), analysis, positions, anchor_chars=anchor_chars,
        budget=budget, chunk_bytes=4096,
    )

    assert anchors == {
        label: full[start:start + anchor_chars] for label, start in positions.items()
    }
    # The file's last third is never read once both windows are complete.
    assert budget.read_bytes < os.path.getsize(path) * 0.8


def test_position_anchor_past_the_end_still_reads_the_whole_file(tmp_path):
    path = _body(tmp_path / "body.txt", 800)
    analysis = analyze_text_file(str(path))
    full = "".join(iter_normalized_text(str(path), analysis.encoding))
    positions = {"near_end": len(full) - 50}

    budget = ReadBudget()
    anchors = extract_position_anchors(
        str(path), analysis, positions, anchor_chars=400,
        budget=budget, chunk_bytes=4096,
    )

    assert anchors == {"near_end": full[-50:]}
    assert budget.read_bytes == os.path.getsize(path)
