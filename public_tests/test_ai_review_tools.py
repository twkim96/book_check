import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

from ai_review_tools import inspect_pair


def pair(tmp_path, left, right):
    a, b = tmp_path / "left.txt", tmp_path / "right.txt"
    a.write_bytes(left)
    b.write_bytes(right)
    return inspect_pair(a, b)


def test_text_equality_containment_and_narrative_punctuation(tmp_path):
    eq = pair(tmp_path, '가 나\n끝'.encode(), '가나 끝'.encode())
    assert eq['comparison']['normalized_equal']
    assert eq['comparison']['normalized_sha256']['left'] == eq['comparison']['normalized_sha256']['right']
    contained = pair(tmp_path, '앞 이야기 끝'.encode(), '앞 이야기 끝 외전'.encode())
    assert contained['comparison']['left_contained_in_right']
    assert not contained['comparison']['right_contained_in_left']
    different = pair(tmp_path, '제1화\n다른 사건\n끝'.encode(), '제1화\n새로운 사건\n끝'.encode())
    assert not different['comparison']['normalized_equal']
    assert not different['comparison']['declared_chapters'][0]['body_equal']
    punctuation = pair(tmp_path, '정말? 끝'.encode(), '정말 끝'.encode())
    assert not punctuation['comparison']['normalized_equal']


def test_cp949_projection_direction_does_not_erase_other_differences(tmp_path):
    clean = '첫 장\u00a0내용? 끝'
    damaged = clean.encode('cp949', errors='replace')
    result = pair(tmp_path, clean.encode(), damaged)
    assert result['comparison']['cp949_replacement_projection_exact'] == ['left_to_right']
    assert not result['comparison']['normalized_equal']
    altered = pair(tmp_path, clean.encode(), damaged.replace('내용'.encode('cp949'), '다름'.encode('cp949')))
    assert altered['comparison']['cp949_replacement_projection_exact'] == []


def test_projection_before_whitespace_normalization_keeps_punctuation(tmp_path):
    clean = '첫 장\u00a0내용? 끝\r\n다음'
    projected = clean.encode('cp949', errors='replace').decode('cp949')
    result = pair(tmp_path, clean.encode(), projected.replace('\r\n', '\n  ').encode('cp949'))
    comparison = result['comparison']
    assert comparison['cp949_replacement_projection_exact'] == []
    assert comparison['cp949_replacement_projection_normalized_exact'] == ['left_to_right']
    assert not comparison['normalized_equal']
    changed = pair(tmp_path, clean.encode(), projected.replace('내용?', '다름?').encode('cp949'))
    assert changed['comparison']['cp949_replacement_projection_normalized_exact'] == []
    punctuation = pair(tmp_path, clean.encode(), projected.replace('내용?', '내용').encode('cp949'))
    assert punctuation['comparison']['cp949_replacement_projection_normalized_exact'] == []


def test_large_chapter_index_crlf_units_and_ambiguity(tmp_path):
    left = ''.join('〈%d화〉\r\n본문 %d\r\n' % (i, i) for i in range(1, 802))
    right = ''.join('제%d화\n본문 %d\n' % (i, i) for i in range(1, 802))
    result = pair(tmp_path, left.encode(), right.encode())
    assert result['status'] == 'evidence_available'
    assert result['comparison']['chapter_counts'] == {'left': 801, 'right': 801}
    assert len(result['comparison']['declared_chapters']) == 801
    assert all(c['unit'] == '화' and c['body_equal'] for c in result['comparison']['declared_chapters'])
    units = pair(tmp_path, '제1부\n본문\n# 2\n별개'.encode(), '제1화\n본문\n# 2\n별개'.encode())
    assert [(c['unit'], c['number']) for c in units['comparison']['declared_chapters']] == [('#', 2)]
    duplicate = pair(tmp_path, '제1화\n하나\n제1화\n둘'.encode(), '제1화\n하나'.encode())
    assert duplicate['comparison']['declared_chapters'] == []
    assert duplicate['comparison']['ambiguous_chapter_keys'][0]['left_count'] == 2


def test_empty_derived_diagnostic_is_not_equal(tmp_path):
    result = pair(tmp_path, '\u00ad'.encode(), '\u00ad'.encode())
    assert not result['comparison']['nfkc_soft_hyphen_diagnostic_equal']


def epub(path, chapters, image=b'image', missing=False):
    manifest = ''.join('<item id="c%d" href="c%d.xhtml" media-type="application/xhtml+xml"/>' % (i, i) for i in range(len(chapters)))
    manifest += '<item id="img" href="image.png" media-type="image/png"/>'
    spine = ''.join('<itemref idref="c%d"/>' % i for i in range(len(chapters)))
    package = '<package xmlns="http://www.idpf.org/2007/opf"><manifest>%s</manifest><spine>%s</spine></package>' % (manifest, spine)
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('META-INF/container.xml', '<container><rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr('book.opf', package)
        for i, chapter in enumerate(chapters):
            z.writestr('c%d.xhtml' % i, '<html><body><p>%s</p><img src="image.png"/></body></html>' % chapter)
        if not missing:
            z.writestr('image.png', image)


def test_epub_spine_and_assets_and_missing_refs(tmp_path):
    a, b = tmp_path / 'a.epub', tmp_path / 'b.epub'
    epub(a, ['1화 사과', '2화 배'], b'illustration-one')
    epub(b, ['1화 사과', '2화 배'], b'illustration-two')
    result = inspect_pair(a, b)
    assert result['status'] == 'evidence_available'
    assert result['comparison']['spine_text_equal']
    assert result['comparison']['left_only_resource_sha256_counts']
    assert result['comparison']['right_only_resource_sha256_counts']
    epub(b, ['1화 사과'], missing=True)
    result = inspect_pair(a, b)
    assert result['status'] == 'unresolved'
    assert 'image.png' in result['sides']['right']['missing_refs']


def test_part_names_are_not_disjoint_proof(tmp_path):
    a, b = tmp_path / 'part1.epub', tmp_path / 'part2.epub'
    epub(a, ['1화 내용'])
    epub(b, ['1화 내용'])
    result = inspect_pair(a, b)
    assert result['comparison']['spine_text_equal']
    assert result['comparison']['shared_spine_item_text_sha256']
    epub(b, ['2화 완전히 다른 내용'])
    result = inspect_pair(a, b)
    assert not result['comparison']['spine_text_equal']
    assert not result['comparison']['shared_spine_item_text_sha256']
    assert 'disjoint' not in result['comparison']


def test_readonly_limits_and_safe_output(tmp_path):
    a, b = tmp_path / 'a.txt', tmp_path / 'b.txt'
    a.write_text('가나다', encoding='utf8')
    b.write_text('가나다', encoding='utf8')
    original = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (a, b)]
    assert inspect_pair(a, b, limits={'max_file_bytes': 1})['status'] == 'unresolved'
    assert inspect_pair(a, b, limits={'max_members': 0})['status'] == 'unresolved'
    link = tmp_path / 'link.txt'
    link.symlink_to(a)
    assert inspect_pair(link, b)['status'] == 'unresolved'
    private = tmp_path / 'private'
    private.mkdir(mode=0o700)
    out = private / 'evidence.json'
    cmd = [sys.executable, str(Path(__file__).resolve().parents[1] / 'backend' / 'ai_review_tools.py'), '--left', str(a), '--right', str(b), '--output', str(out)]
    subprocess.run(cmd, check=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    assert json.loads(out.read_text())['status'] == 'evidence_available'
    assert out.stat().st_mode & 0o777 == 0o600
    assert subprocess.run(cmd, capture_output=True).returncode != 0
    assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in (a, b)] == original


def test_parent_reference_and_missing_evidence_are_refused(tmp_path, monkeypatch):
    import sys

    import pytest

    import ai_review_tools

    with pytest.raises(ValueError, match="unsafe"):
        ai_review_tools._resolve("OEBPS/text/ch1.xhtml", "../../..")
    monkeypatch.setattr(sys, "argv", ["ai_review_tools.py", "--left", str(tmp_path / "없음1.txt"),
                                      "--right", str(tmp_path / "없음2.txt")])
    assert ai_review_tools.main() == 1
