"""Bounded, candidate-only recall from normalized text.

Signatures are hints for subsequent body comparison, never proof of similarity.
Offsets count normalized Unicode code points, not bytes or original-text offsets.
"""

from collections import Counter
from hashlib import sha256
import re


_HEX = re.compile(r"[0-9a-f]{64}\Z")
_WINDOW = 64
_LIMIT = 64


_MARKER = re.compile("[" + "".join(re.escape(chr(code))
    for lo, hi, divisor, remainder in ((32, 127, 17, 0), (0xAC00, 0xD7A4, 257, 17), (0x3400, 0xA000, 257, 17))
    for code in range(lo, hi) if code % divisor == remainder) + "]")


class ContentSketch:
    """Keep the 64 smallest unique window digests across contiguous feeds."""

    def __init__(self):
        self._tail = ""
        self._length = 0
        self._digests = {}
        self._largest = None

    def feed(self, normalized_chunk: str):
        text = self._tail + normalized_chunk
        base = self._length - len(self._tail)
        for match in _MARKER.finditer(text, 0, max(0, len(text) - _WINDOW + 1)):
            index = match.start()
            window = text[index:index + _WINDOW]
            digest = sha256(window.encode("utf-8")).hexdigest()
            offset = base + index
            if digest in self._digests:
                self._digests[digest] = min(self._digests[digest], offset)
                continue
            if len(self._digests) == _LIMIT and digest >= self._largest:
                continue
            counts = Counter(window)
            if len(counts) < 8 or max(counts.values()) > 32:
                continue
            if len(self._digests) == _LIMIT:
                del self._digests[self._largest]
            self._digests[digest] = offset
            self._largest = max(self._digests)
        self._length += len(normalized_chunk)
        self._tail = text[-(_WINDOW - 1):]

    def signatures(self):
        return tuple(sorted(self._digests.items()))


def recall_signature_pairs(records, *, max_group_files=16, max_pairs=50000):
    """Return candidate pairs, counts and explicit incomplete-join reasons.

    Records use string keys and contain a normalized length and up to 64
    (lowercase SHA256, offset) entries. Malformed cached entries are ignored.
    Common postings are deliberately excluded, not treated as an overflow.
    A pair cap stops the join; returned evidence can then be incomplete.
    """
    if max_group_files < 2 or max_pairs < 0:
        raise ValueError("invalid recall bounds")
    stats = {"invalid_records": 0, "invalid_signatures": 0,
             "eligible_files": 0, "common_signatures": 0,
             "pair_count": 0, "candidate_count": 0, "pair_overflow": 0}
    postings = {}
    lengths = {}
    for key in sorted(records):
        record = records[key]
        if not isinstance(record, dict):
            stats["invalid_records"] += 1
            continue
        length = record.get("normalized_length")
        entries = record.get("signatures")
        if (type(length) is not int or length < 0 or
                not isinstance(entries, (tuple, list))):
            stats["invalid_records"] += 1
            continue
        if length < 100000:
            continue
        lengths[key] = length
        stats["eligible_files"] += 1
        seen = {}
        for entry in entries[:_LIMIT]:
            if (not isinstance(entry, (tuple, list)) or len(entry) != 2 or
                    not isinstance(entry[0], str) or not _HEX.fullmatch(entry[0]) or
                    type(entry[1]) is not int or entry[1] < 0 or
                    entry[1] + _WINDOW > length):
                stats["invalid_signatures"] += 1
                continue
            digest, offset = entry
            seen[digest] = min(offset, seen.get(digest, offset))
        if len(entries) > _LIMIT:
            stats["invalid_signatures"] += len(entries) - _LIMIT
        for digest, offset in seen.items():
            group = postings.setdefault(digest, [])
            if len(group) <= max_group_files:
                group.append((key, offset))

    pairs = {}
    stops = []
    overflow = False
    for digest in sorted(postings):
        group = postings[digest]
        if len(group) > max_group_files:
            stats["common_signatures"] += 1
            continue
        for i, (left, left_offset) in enumerate(group):
            for right, right_offset in group[i + 1:]:
                pair = (left, right)
                if pair not in pairs:
                    if len(pairs) >= max_pairs:
                        stats["pair_overflow"] += 1
                        stops.append("max_pairs_exceeded")
                        overflow = True
                        break
                    pairs[pair] = []
                pairs[pair].append((left_offset, right_offset))
            if overflow:
                break
        if overflow:
            break
    stats["pair_count"] = len(pairs)
    result = []
    for (left, right), offsets in sorted(pairs.items()):
        left_span = max(p[0] for p in offsets) - min(p[0] for p in offsets)
        right_span = max(p[1] for p in offsets) - min(p[1] for p in offsets)
        if (len(offsets) >= 3 and left_span * 5 >= lengths[left] and
                right_span * 5 >= lengths[right]):
            result.append((left, right, {
                "version": 1, "shared_count": len(offsets),
                "left_offset_span": left_span, "right_offset_span": right_span,
                "candidate_only": True,
            }))
    stats["candidate_count"] = len(result)
    return result, stats, stops
