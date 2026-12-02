"""Deterministic copy evidence after identity, independent of filenames/location.

Offsets are NFC/whitespace-normalized character positions, never raw splice
coordinates. Missing-looking passages are AI review candidates, not new prose.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import asdict

from text_preview import (
    NormalizationDeferred, OrderedBodyCoverage, _BoundedSequenceMatcher, _bounded_character_coverage,
    ordered_body_alignment, ordered_body_coverage_sufficient,
)

COPY_SELECTION_VERSION = "copy-selection-v3"
MATERIAL_GAP_CHARS = 2_048
MAX_COPY_CHARS = 64_000_000
MAX_SEARCH_CHARS = 128_000_000
MAX_INSPECTED_GAPS = 16
_CHAPTER_MARKER = r"(?:[#<〈]*(?:EP[.]?|제)?\d+(?:화|회|장|권)|외전\d+화)"
_CHAPTER = re.compile("^" + _CHAPTER_MARKER, re.I)
_BARE_CHAPTER = re.compile(_CHAPTER_MARKER + r"[.>〉-]*", re.I)
_NOISE = re.compile(
    r"^(?:[─━=*_\-]{4,}|[⚠※]*공유금지[,·]?개인소장|"
    r"[.]*번호:\d+글쓴이:.*조회:\d+날짜:.*)$"
)


def _offsets(sequence):
    result = [0]
    for weight in sequence.weights:
        result.append(result[-1] + weight)
    return result


def _proof_for_alignment(source, target, alignment, *, reverse=False):
    indices = {j if reverse else i for i, j in alignment}
    matched = sum(source.weights[i] for i in indices)
    longest = current = 0
    for i, weight in enumerate(source.weights):
        if i in indices:
            longest = max(longest, current); current = 0
        else:
            current += weight
    counts = Counter(source.lines); other = Counter(target.lines)
    return OrderedBodyCoverage(
        source.total_chars, target.total_chars, len(source.lines), len(target.lines),
        matched, len(indices), matched * 1_000_000 // max(1, source.total_chars),
        max(longest, current), sum(w for t, w in zip(source.lines, source.weights)
                                  if counts[t] > 64 or other[t] > 64),
    )


def _is_chapter(line):
    return len(line) <= 160 and bool(_CHAPTER.match(line))


def _is_content_line(line):
    # Keep everything written after a marker. In particular, numbered prose
    # and chapter titles can themselves contain unrepeated material.
    return not _NOISE.fullmatch(line) and not _BARE_CHAPTER.fullmatch(line)


def _content(lines):
    return "".join(line for line in lines if _is_content_line(line))


def assess_copy_pair(left, right):
    """Return both unchanged 95% proofs plus bounded copy/repair evidence."""
    try:
        forward, alignment = ordered_body_alignment(left, right)
    except NormalizationDeferred:
        refined = _bounded_character_coverage(left, right)
        if refined is None:
            raise
        reverse = _bounded_character_coverage(right, left)
        return {
            "version": COPY_SELECTION_VERSION, "status": "character_refinement_only",
            "action": "policy_default", "preferred_side": None,
            "coordinate_system": "NFC_whitespace_normalized_characters",
            "left_to_right": asdict(refined),
            "right_to_left": asdict(reverse) if reverse else None,
            "reason": "line graph deferred; strict character identity proof only",
        }
    reverse = _proof_for_alignment(right, left, alignment, reverse=True)
    if not ordered_body_coverage_sufficient(forward):
        refined = _bounded_character_coverage(left, right)
        if refined is not None:
            forward = refined
    if not ordered_body_coverage_sufficient(reverse):
        refined = _bounded_character_coverage(right, left)
        if refined is not None:
            reverse = refined
    evidence = {
        "version": COPY_SELECTION_VERSION, "status": "compared",
        "action": "policy_default", "preferred_side": None,
        "coordinate_system": "NFC_whitespace_normalized_characters",
        "left_to_right": asdict(forward), "right_to_left": asdict(reverse),
        "reason": "existing 95% identity/declared-coordinate rules still apply",
    }
    if left.total_chars + right.total_chars > MAX_COPY_CHARS:
        evidence.update(status="coverage_limited", action="ai_review", reason="copy evidence character budget")
        return evidence
    sequences = (left, right); texts = tuple("".join(s.lines) for s in sequences)
    offsets = tuple(_offsets(s) for s in sequences)
    # Gap text is searched with separators and chapter headings removed
    # (_content), so the haystack must be filtered the same way; otherwise one
    # divider line inside a repeated block hides the repeat.
    content_texts = tuple(_content(s.lines) for s in sequences)
    content_offsets = []
    for s_ in sequences:
        running = [0]
        for line in s_.lines:
            running.append(running[-1] + (len(line) if _is_content_line(line) else 0))
        content_offsets.append(running)
    counts = tuple(Counter(s.lines) for s in sequences)
    # Three independently unique matched lines at each flank prevent a single
    # common ending/heading or advertising line from proving a narrative hole.
    def flank(index, step):
        unique = chars = 0
        for p in range(index, index + step * 6, step):
            if not 0 <= p < len(alignment):
                break
            i, j = alignment[p]
            if p != index:
                pi, pj = alignment[p-step]
                if (i-pi, j-pj) != (step, step):
                    break
            token = left.lines[i]
            chars += len(token)
            unique += int(len(token) >= 16 and counts[0][token] == counts[1][token] == 1)
        return unique >= 3 and chars >= 64

    boundaries = [(-1, -1)] + list(alignment) + [(len(left.lines), len(right.lines))]
    gaps = []
    for n, ((pi, pj), (ni, nj)) in enumerate(zip(boundaries, boundaries[1:])):
        ranges = ((pi+1, ni), (pj+1, nj))
        lengths = [offsets[s][b]-offsets[s][a] for s, (a, b) in enumerate(ranges)]
        if not any(lengths):
            continue
        gaps.append((max(lengths), n, ranges, lengths))
    # Even sub-512-character gaps can make up a missing scene. Coalesce
    # nearby gaps before applying the material threshold to unmatched text.
    merged = []; components = {}
    for gap in gaps:
        if merged:
            prior = merged[-1]
            between = [offsets[s][gap[2][s][0]]-offsets[s][prior[2][s][1]] for s in (0, 1)]
            span = max(offsets[s][gap[2][s][1]]-offsets[s][prior[2][s][0]] for s in (0, 1))
            if max(between) <= 512 and span <= 32_000:
                ranges = tuple((prior[2][s][0], gap[2][s][1]) for s in (0, 1))
                lengths = [offsets[s][b]-offsets[s][a] for s, (a, b) in enumerate(ranges)]
                merged[-1] = (max(lengths), prior[1], ranges, lengths, gap[1])
                components[prior[1]].append(gap[2])
                continue
        merged.append((*gap, gap[1]))
        components[gap[1]] = [gap[2]]
    gaps = [(length, n, ranges, lengths) for length, n, ranges, lengths, _ in merged]
    end_indices = {n: end for _, n, _, _, end in merged}
    significant = sorted(gaps, reverse=True)[:MAX_INSPECTED_GAPS]
    def material(lines, text):
        return len(text) >= MATERIAL_GAP_CHARS or (
            len(text) >= 512 and any(_is_chapter(line) for line in lines))
    def unmatched_text(side, gap_index):
        lines = sequences[side].lines
        ranges = (pair[side] for pair in components[gap_index])
        return "".join(_content(lines[start:end]) for start, end in ranges)

    inspected = {n for _, n, _, _ in significant}
    uninspected = sum(any(material(sequences[side].lines[a:b], unmatched_text(side, n))
                          for side, (a, b) in enumerate(ranges))
                      for _, n, ranges, _ in gaps if n not in inspected)
    unresolved = uninspected > 0
    details = []; holes = set(); extensions = set(); unique_sides = set()
    redundant = [0, 0]; search_budget = MAX_SEARCH_CHARS
    for _, n, ranges, lengths in significant:
        end_n = end_indices[n]
        near_start, near_end = n == 0, end_n == len(alignment)
        paired_flanks = not near_start and not near_end and flank(n-1, -1) and flank(end_n, 1)
        contents = [_content(sequences[s].lines[a:b]) for s, (a, b) in enumerate(ranges)]
        unmatched = [unmatched_text(side, n) for side in (0, 1)]
        local_revision = False
        if min(map(len, contents)) >= 512 and max(map(len, contents)) <= 8_192:
            try:
                matcher = _BoundedSequenceMatcher(None, *contents, autojunk=True, work_budget=[4_000_000])
                shared = sum(block.size for block in matcher.get_matching_blocks())
                local_revision = shared * 1_000_000 // max(map(len, contents)) >= 950_000
            except NormalizationDeferred:
                pass
        for side, (a, b) in enumerate(ranges):
            lines = sequences[side].lines[a:b]; text = _content(lines)
            if not material(lines, unmatched[side]):
                if lengths[side] >= MATERIAL_GAP_CHARS and not text:
                    redundant[side] += lengths[side]
                continue
            lo, hi = offsets[side][a], offsets[side][b]
            kind = "unique_or_revised"
            if local_revision:
                details.append({"side": ("left", "right")[side], "normalized_range": [lo, hi],
                                "content_chars": len(text), "kind": "small_local_revision"})
                continue
            cost = len(texts[side]) + len(texts[1-side])
            if cost > search_budget:
                kind = "search_deferred"; unresolved = True
            else:
                search_budget -= cost
                # Exact whole-passage searches, not a first probe or a gap-size
                # threshold, identify displaced/duplicated material.
                self_text = content_texts[side]
                clo, chi = content_offsets[side][a], content_offsets[side][b]
                repeated = self_text.find(text, 0, clo) >= 0 or self_text.find(text, chi) >= 0
                reordered = content_texts[1-side].find(text) >= 0
                if reordered:
                    kind = "repeat_or_reorder"; redundant[side] += lengths[side]
                else:
                    # A self-repeat is not disposable until one full occurrence
                    # is proved in the other surviving file.
                    if repeated:
                        kind = "self_repeat_without_surviving_copy"
                    unique_sides.add(side)
                    other_content = unmatched[1-side]
                    if paired_flanks and len(other_content) <= 32:
                        holes.add(side); kind = "anchored_missing_passage_candidate"
                    if near_end and len(other_content) <= 128 and flank(n-1, -1):
                        extensions.add(side); kind = "tail_extension_candidate"
            details.append({
                "side": ("left", "right")[side], "normalized_range": [lo, hi],
                "counterpart_range": [offsets[1-side][ranges[1-side][0]], offsets[1-side][ranges[1-side][1]]],
                "content_chars": len(text), "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "kind": kind, "paired_unique_flanks": paired_flanks,
            })
    evidence.update(
        gaps=details, inspected_material_gaps=len(significant),
        uninspected_material_gaps=uninspected,
        repetitive_or_interface_chars={"left": redundant[0], "right": redundant[1]},
        effective_body_chars={"left": max(0, left.total_chars-redundant[0]),
                              "right": max(0, right.total_chars-redundant[1])},
        chapter_marker_counts={"left": sum(_is_chapter(t) for t in left.lines),
                               "right": sum(_is_chapter(t) for t in right.lines)},
        search_chars=MAX_SEARCH_CHARS-search_budget,
    )
    if unresolved:
        evidence.update(status="coverage_limited", action="ai_review", reason="copy passage search budget")
    elif len(holes) == 2 or any(1-side in extensions for side in holes):
        evidence.update(action="ai_review_merge", reason="internal passage and later content require source-span review")
    elif len(unique_sides) == 2:
        evidence.update(action="ai_review", reason="both copies have material non-repeated differences")
    elif len(holes) == 1:
        side = next(iter(holes))
        if unique_sides <= {side}:
            evidence.update(preferred_side=("left", "right")[side], action="prefer_copy",
                            reason="only this copy preserves anchored passage; other differences are exact repeats/interface")
        else:
            evidence.update(action="ai_review", reason="both copies have material non-repeated differences")
    elif redundant[0] != redundant[1]:
        side = 0 if redundant[0] < redundant[1] else 1
        if 1-side not in unique_sides:
            evidence.update(preferred_side=("left", "right")[side], action="prefer_copy",
                            reason="other extra material consists of exact repeats/interface")
    if not evidence["preferred_side"]:
        # Default larger-body choice remains valid for small revisions. These
        # diagnostics never turn one altered character into a dual-copy rule.
        evidence.setdefault("reason", "existing copy-selection policy")
    return evidence


# Gap kinds where the side holds material (>= MATERIAL_GAP_CHARS or a whole
# chapter) found nowhere in the other copy. Discarding that side loses text;
# small local revisions and exact repeats/reorders are not in this set.
UNIQUE_MATERIAL_KINDS = frozenset({
    "unique_or_revised", "tail_extension_candidate",
    "anchored_missing_passage_candidate", "self_repeat_without_surviving_copy",
    "search_deferred",
})


def unique_material_sides(evidence):
    """Sides ('left'/'right') that hold unique material text."""
    if not isinstance(evidence, dict):
        return set()
    return {gap.get("side") for gap in evidence.get("gaps") or ()
            if isinstance(gap, dict) and gap.get("kind") in UNIQUE_MATERIAL_KINDS}


def needs_copy_review(evidence):
    return isinstance(evidence, dict) and evidence.get("action") in {"ai_review", "ai_review_merge"}
