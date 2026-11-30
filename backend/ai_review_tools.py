"""Read-only, bounded evidence for an AI book review; never a disposal decision."""
from __future__ import annotations

import argparse
import codecs
from collections import Counter
from dataclasses import asdict
import hashlib
import io
import stat
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import posixpath
import re
import unicodedata
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
import zipfile

from mutation_io import (assert_private_directory_fd, evidence_matches,
                         inspect_epub_reading_payload, inspect_epub_spine_text,
                         inspect_normalized_text, inspect_open_regular_file_fd,
                         opened_directory_nofollow, opened_regular_file_nofollow,
                         _normalized_epub_visible_text)

_DEFAULTS = {"max_file_bytes": 64 * 1024 * 1024, "max_uncompressed_bytes": 128 * 1024 * 1024,
             "max_members": 5000, "max_spine_member_bytes": 16 * 1024 * 1024}
_HEADER = re.compile(
    r"(?m)^[ \t]*(?:〈[ \t]*(?P<angle_num>\d{1,5})[ \t]*"
    r"(?P<angle_unit>화|장|회|부|권)[ \t]*〉"
    r"|(?:제[ \t]*)?(?P<num>\d{1,5})[ \t]*(?P<unit>화|장|회|부|권)"
    r"|\#[ \t]*(?P<hash_num>\d{1,5})(?=[ \t]*\r?$))[ \t]*(?:[^\r\n]{0,100})\r?$"
)


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _norm(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", text).lstrip("\ufeff"))


def _decode(raw):
    encodings = (("utf-8-sig",) if raw.startswith(codecs.BOM_UTF8) else
                 ("utf-16-le",) if raw.startswith(codecs.BOM_UTF16_LE) else
                 ("utf-16-be",) if raw.startswith(codecs.BOM_UTF16_BE) else ("utf-8", "cp949"))
    for encoding in encodings:
        try:
            return raw.decode(encoding).lstrip("\ufeff"), encoding
        except UnicodeDecodeError:
            pass
    raise ValueError("strict text decoding failed")


def _chapters(text):
    matches = list(_HEADER.finditer(text))
    return [{"number": int(m.group("angle_num") or m.group("num") or m.group("hash_num")),
             "unit": m.group("angle_unit") or m.group("unit") or "#",
             "header": m.group().strip(),
             "body": _norm(text[m.end():matches[i + 1].start() if i + 1 < len(matches) else len(text)])}
            for i, m in enumerate(matches)]


def _read(path, limit):
    with opened_regular_file_nofollow(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)) as fd:
        if os.fstat(fd).st_size > limit:
            raise ValueError("file byte limit exceeded")
        before = inspect_open_regular_file_fd(fd)
        if before.size > limit:
            raise ValueError("file byte limit exceeded")
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        remaining = before.size
        while remaining:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError("short read")
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        after = inspect_open_regular_file_fd(fd)
        if not evidence_matches(before, after) or _digest(raw) != before.sha256:
            raise ValueError("source changed during read")
        return raw, before


def _txt(path, raw, identity):
    text, encoding = _decode(raw)
    evidence, normal_digest = inspect_normalized_text(path)
    if not evidence_matches(identity, evidence):
        raise ValueError("source changed during normalization")
    norm = _norm(text)
    if _digest(norm.encode()) != normal_digest:
        raise ValueError("normalization mismatch")
    return {"text": text, "norm": norm, "encoding": encoding, "chapters": _chapters(text),
            "normalized_sha256": normal_digest}


class _References(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs = []

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key in ("src", "href", "poster", "data", "xlink:href") and value:
                self.refs.append(value)


def _resolve(base, href):
    parts = urlsplit(href)
    if parts.scheme or parts.netloc:
        return None
    if not parts.path:
        return ""
    path = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(parts.path)))
    if path == ".." or path.startswith("../") or path.startswith("/") or "\\" in path:
        raise ValueError("unsafe EPUB reference")
    return path


def _epub(raw, limits):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > limits["max_members"] or sum(i.file_size for i in infos) > limits["max_uncompressed_bytes"]:
            raise ValueError("EPUB archive budget exceeded")
        names = [i.filename for i in infos]
        folded = {unicodedata.normalize("NFC", n) for n in names}
        if len(set(names)) != len(names) or len(folded) != len(names) or any(n.startswith("/") or "\\" in n or any(p in ("", ".", "..") for p in n.split("/")) for n in names):
            raise ValueError("ambiguous or unsafe EPUB member")
        if any(i.flag_bits & 0x1 or stat.S_ISLNK(i.external_attr >> 16) for i in infos):
            raise ValueError("encrypted or symlink EPUB member")
        # Count bytes actually inflated: a forged header size must not let
        # a member expand past the budget.
        data, total = {}, 0
        for info in infos:
            chunks = []
            with z.open(info) as member:
                while True:
                    chunk = member.read(1 << 20)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limits["max_uncompressed_bytes"]:
                        raise ValueError("EPUB archive budget exceeded")
                    chunks.append(chunk)
            data[info.filename] = b"".join(chunks)
    opfs = [n for n in names if n.lower().endswith(".opf")]
    if "META-INF/container.xml" in data:
        root = ET.fromstring(data["META-INF/container.xml"])
        opfs = [e.attrib["full-path"] for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "rootfile" and "full-path" in e.attrib]
    if len(opfs) != 1 or opfs[0] not in data:
        raise ValueError("EPUB package missing or ambiguous")
    opf = opfs[0]
    root = ET.fromstring(data[opf])
    items = {}
    missing = []
    external = []
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] != "item":
            continue
        ident = el.get("id")
        if not ident or ident in items or not el.get("href"):
            raise ValueError("invalid EPUB manifest")
        member = _resolve(opf, el.get("href"))
        if member is None:
            external.append(el.get("href"))
        elif member not in data:
            missing.append(member)
        items[ident] = member
    spine = []
    incomplete_spine = False
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] != "itemref":
            continue
        member = items.get(el.get("idref"))
        if not member or member not in data:
            missing.append("spine:" + str(el.get("idref")))
            incomplete_spine = True
            continue
        if len(data[member]) > limits["max_spine_member_bytes"]:
            raise ValueError("EPUB spine member budget exceeded")
        text = _normalized_epub_visible_text(data[member])
        spine.append({"member": member, "text": text, "text_sha256": _digest(text.encode())})
    if not spine and not incomplete_spine:
        raise ValueError("empty EPUB spine")
    for name, content in data.items():
        if name.lower().endswith((".html", ".htm", ".xhtml", ".svg", ".css")):
            try:
                text = content.decode("utf-8-sig")
            except UnicodeDecodeError:
                external.append("unscanned-encoding:" + name)
                continue
            parser = _References()
            if not name.lower().endswith(".css"):
                parser.feed(text)
            refs = parser.refs + re.findall(r"url\(\s*['\"]?([^)'\"]+)", text, re.I)
            for ref in refs:
                resolved = _resolve(name, ref)
                if resolved is None:
                    external.append(ref)
                elif resolved and resolved not in data:
                    missing.append(resolved)
    spine_names = {x["member"] for x in spine}
    resources = Counter(_digest(v) for n, v in data.items() if n not in spine_names and n != opf and n.lower() not in ("meta-inf/container.xml", "mimetype"))
    return {"spine": spine, "resources": resources, "missing_refs": sorted(set(missing)),
            "unresolved_refs": sorted(set(external)), "incomplete_spine": incomplete_spine}


def _side(path, limits):
    raw, identity = _read(path, limits["max_file_bytes"])
    suffix = Path(path).suffix.lower()
    result = {"identity": asdict(identity), "format": suffix.lstrip(".")}
    if suffix == ".txt":
        return result, _txt(path, raw, identity)
    if suffix != ".epub":
        raise ValueError("only TXT and EPUB are supported")
    parsed = _epub(raw, limits)
    for key, fn in (("spine_helper", inspect_epub_spine_text), ("payload_helper", inspect_epub_reading_payload)):
        try:
            kwargs = {k: v for k, v in limits.items() if k != "max_spine_member_bytes" or key == "spine_helper"}
            evidence = fn(path, **kwargs)
            if not evidence_matches(identity, evidence.file_evidence):
                raise ValueError("source changed during EPUB inspection")
            result[key] = asdict(evidence)
        except Exception as exc:
            result[key] = {"error": str(exc)}
    result.update({"spine": [{k: v for k, v in c.items() if k != "text"} for c in parsed["spine"]],
                   "missing_refs": parsed["missing_refs"], "unresolved_refs": parsed["unresolved_refs"],
                   "incomplete_spine": parsed["incomplete_spine"],
                   "reference_scan": "manifest, HTML attributes and CSS url; not exhaustive"})
    return result, parsed


def inspect_pair(left_path, right_path, *, limits=None):
    """Return bounded candidate evidence; no result authorizes deletion or proves semantic identity."""
    result = {"status": "unresolved", "purpose": "candidate evidence only; no semantic or deletion decision", "sides": {}}
    try:
        if limits is not None and not isinstance(limits, dict):
            raise ValueError("limits must be a mapping")
        settings = dict(_DEFAULTS)
        if limits:
            if set(limits) - set(settings):
                raise ValueError("unknown limit")
            settings.update(limits)
        if any(type(v) is not int or v <= 0 for v in settings.values()):
            raise ValueError("limits must be positive integers")
        result["limits"] = settings
        left, a = _side(left_path, settings)
        result["sides"]["left"] = left
        right, b = _side(right_path, settings)
        result["sides"]["right"] = right
        if left["format"] != right["format"]:
            raise ValueError("cross-format comparison unsupported")
        if left["format"] == "txt":
            x, y = a["norm"], b["norm"]
            indexed = []
            for side in (a, b):
                index = {}
                for chapter in side["chapters"]:
                    index.setdefault((chapter["unit"], chapter["number"]), []).append(chapter)
                indexed.append(index)
            chapters = []
            ambiguous = []
            for key in indexed[0].keys() & indexed[1].keys():
                left_chapters, right_chapters = indexed[0][key], indexed[1][key]
                if len(left_chapters) != 1 or len(right_chapters) != 1:
                    ambiguous.append({"unit": key[0], "number": key[1], "left_count": len(left_chapters), "right_count": len(right_chapters)})
                    continue
                ca, cb = left_chapters[0], right_chapters[0]
                chapters.append({"unit": key[0], "number": key[1], "body_equal": bool(ca["body"]) and ca["body"] == cb["body"], "header_equal": ca["header"] == cb["header"]})
            chapters.sort(key=lambda c: (c["unit"], c["number"]))
            ambiguous.sort(key=lambda c: (c["unit"], c["number"]))
            projection, normalized_projection = [], []
            for name, src, dst in (("left_to_right", a, b), ("right_to_left", b, a)):
                if src["encoding"] in ("utf-8", "utf-8-sig") and dst["encoding"] == "cp949":
                    projected = src["text"].encode("cp949", errors="replace").decode("cp949")
                    if projected != src["text"]:
                        if projected == dst["text"]:
                            projection.append(name)
                        if _norm(projected) and _norm(projected) == _norm(dst["text"]):
                            normalized_projection.append(name)
            derived = lambda s: _norm(unicodedata.normalize("NFKC", s).replace("\u00ad", ""))
            result["comparison"] = {"normalized_equal": bool(x) and x == y, "left_contained_in_right": bool(x) and x in y,
                                    "right_contained_in_left": bool(y) and y in x,
                                    "normalized_sha256": {"left": a["normalized_sha256"], "right": b["normalized_sha256"]},
                                    "cp949_replacement_projection_exact": projection,
                                    "cp949_replacement_projection_normalized_exact": normalized_projection,
                                    "cp949_projection_note": "loss-direction diagnostic only; replacement may lose content, never a deletion decision",
                                    "nfkc_soft_hyphen_diagnostic_equal": bool(derived(a["text"])) and derived(a["text"]) == derived(b["text"]),
                                    "nfkc_soft_hyphen_note": "derived diagnostic only; soft hyphens are removed only in this comparison",
                                    "declared_chapters": chapters,
                                    "ambiguous_chapter_keys": ambiguous,
                                    "chapter_counts": {"left": len(a["chapters"]), "right": len(b["chapters"])},
                                    "chapter_numbers": {"left": [c["number"] for c in a["chapters"]], "right": [c["number"] for c in b["chapters"]]},
                                    "text_differs_but_nfc_whitespace_normalized_equal": a["text"] != b["text"] and bool(x) and x == y}
        else:
            sa, sb = a["spine"], b["spine"]
            ta, tb = "".join(c["text"] for c in sa), "".join(c["text"] for c in sb)
            ra, rb = a["resources"], b["resources"]
            result["comparison"] = {"spine_text_equal": bool(ta) and ta == tb,
                                    "spine_text_scope": "all spine items including navigation; containment may be obscured by navigation text",
                                    "left_text_contained_in_right": bool(ta) and ta in tb,
                                    "right_text_contained_in_left": bool(tb) and tb in ta,
                                    "left_only_resource_sha256_counts": dict(ra - rb), "right_only_resource_sha256_counts": dict(rb - ra),
                                    "shared_spine_item_text_sha256": sorted(set(c["text_sha256"] for c in sa if c["text"]) & set(c["text_sha256"] for c in sb if c["text"]))}
            if a["missing_refs"] or b["missing_refs"] or a["unresolved_refs"] or b["unresolved_refs"] or a["incomplete_spine"] or b["incomplete_spine"] or any("error" in side[k] for side in (left, right) for k in ("spine_helper", "payload_helper")):
                result["reason"] = "EPUB references or structural inspection unresolved"
                return result
        for path, side in ((left_path, left), (right_path, right)):
            with opened_regular_file_nofollow(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)) as fd:
                current = inspect_open_regular_file_fd(fd)
            previous = side["identity"]
            if any(getattr(current, key) != previous[key] for key in ("dev", "ino", "size", "mtime_ns", "sha256")):
                raise ValueError("source changed during comparison")
        result["status"] = "evidence_available"
    except Exception as exc:
        result["reason"] = str(exc)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--left", required=True)
    parser.add_argument("--right", required=True)
    parser.add_argument("--output", help="new file in an existing private 0700 directory")
    args = parser.parse_args()
    result = inspect_pair(args.left, args.right)
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    # A caller (or a person) must not read "no evidence" as success.
    exit_code = 0 if result.get("status") == "evidence_available" else 1
    if not args.output:
        print(output, end="")
        return exit_code
    path = Path(args.output)
    with opened_directory_nofollow(path.parent) as directory:
        assert_private_directory_fd(directory)
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
