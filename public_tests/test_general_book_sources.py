import json
import sys
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import general_book_sources as books


def epub(tmp_path, *, cover=True):
    path = tmp_path / 'book.epub'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('META-INF/container.xml', '<container><rootfiles><rootfile full-path="OPS/content.opf"/></rootfiles></container>')
        z.writestr('OPS/content.opf', '''<package xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf"><metadata><dc:title>Title</dc:title><dc:creator>Author</dc:creator><dc:creator opf:role="trl">Translator</dc:creator><dc:identifier>urn:isbn:978-1-234567-89-7</dc:identifier><dc:subject>Fiction</dc:subject></metadata><manifest><item id="cover" href="cover.jpg" media-type="image/jpeg" properties="cover-image"/></manifest></package>''' if cover else '<package><metadata/><manifest/></package>')
        if cover:
            z.writestr('OPS/cover.jpg', b'cover')
    return path


def test_epub_path_and_open_file(tmp_path):
    path = epub(tmp_path)
    with path.open('rb') as f:
        data = books.read_epub_metadata(f)
        assert not f.closed
        assert books.read_epub_cover(f) == (b'cover', 'image/jpeg')
    assert data['title'] == 'Title'
    assert data['author'] == 'Author' and data['translator'] == 'Translator'
    assert data['isbn'] == '9781234567897'
    assert data['classification'] == ['Fiction'] and data['has_cover']
    assert books.read_epub_cover(epub(tmp_path, cover=False)) is None


def test_epub_rejects_large_or_unsafe_resources(tmp_path, monkeypatch):
    path = epub(tmp_path)
    monkeypatch.setattr(books, '_COVER_LIMIT', 3)
    with pytest.raises(ValueError):
        books.read_epub_metadata(path)
    assert books._resource_path('OPS', '../image.jpg') == 'image.jpg'
    with pytest.raises(ValueError):
        books._resource_path('OPS', '../../outside')


def detail(source, ident, isbn='9781234567897'):
    book = {'@type': ['Book', 'Product'], 'name': '제목', 'author': {'name': '작가'}, 'translator': {'name': '번역가'}, 'publisher': {'name': '출판사'}, 'genre': ['소설', '추리'], 'description': '설명', 'image': {'url': 'https://image.yes24.com/cover.jpg'}}
    if source == 'aladin':
        book['workExample'] = [{'isbn': isbn, 'bookFormat': 'https://schema.org/EBook'}]
    else:
        book.update(isbn=isbn, bookFormat='https://schema.org/Paperback')
    return '<script type="application/ld+json">' + json.dumps(book) + '</script>'


def test_isbn_first_extracts_and_canonicalizes():
    calls = []
    def fetch(url):
        calls.append(url)
        if 'wsearchresult' in url:
            assert parse_qs(urlsplit(url).query)['SearchWord'] == ['9781234567897']
            return '<a class="bo3" href="https://evil.example/shop/wproduct.aspx?ItemId=2">제목</a><a class="bo3" href="/shop/wproduct.aspx?ItemId=123&amp;foo=1">제목</a>'
        return detail('aladin', '123')
    result = books.lookup_books('제목', '작가', '978-1-234567-89-7', fetch_text=fetch)
    assert len(calls) == 2 and result[0]['id'] == 'aladin:123'
    assert result[0]['url'] == 'https://www.aladin.co.kr/shop/wproduct.aspx?ItemId=123'
    assert result[0]['format'] == 'ebook' and result[0]['translator'] == '번역가'
    assert result[0]['classification'] == ['소설', '추리']


def test_aladin_ebook_uses_product_meta_when_json_ld_omits_format():
    url = 'https://www.aladin.co.kr/shop/wproduct.aspx?ItemId=123'
    html = '<meta name="title" content="[전자책] 제목 : 알라딘">'
    html += '<meta property="og:barcode" content="9791189571962">'
    html += '<script type="application/ld+json">{"@type":"Book","name":"제목"}</script>'
    book = books._detail('aladin', url, html)
    assert book['format'] == 'ebook' and book['isbn'] == '9791189571962'


def test_fallback_yes24_and_shortlist():
    calls = []
    def fetch(url):
        calls.append(url)
        if 'aladin.co.kr' in url:
            raise OSError('unavailable')
        if '/Product/Search?' in url:
            return '<a class="gd_name" href="/product/goods/9">제목</a><ul id="yesSchList"><li><a class="gd_name" href="/product/goods/1">다른 책</a></li><li><a class="gd_name" href="/product/goods/2">제목</a></li></ul>'
        assert url.endswith('/2')
        return detail('yes24', '2')
    result = books.lookup_books('제목', '작가', None, fetch_text=fetch)
    assert result[0]['id'] == 'yes24:2' and result[0]['format'] == 'print'
    assert len(calls) == 3


def test_empty_and_unreliable_distinguished():
    assert books.lookup_books('없는 책', None, None, fetch_text=lambda url: '검색 결과가 없습니다') == []
    with pytest.raises(books.SourceError):
        books.lookup_books('책', None, None, fetch_text=lambda url: '<html>blocked</html>')
    assert books.lookup_books('없는 책', None, None, fetch_text=lambda url: '<html>blocked</html>' if 'aladin' in url else '검색 결과가 없습니다') == []


def test_mismatched_isbn_falls_back_to_title():
    queries = []
    def fetch(url):
        if 'wsearchresult' in url:
            q = parse_qs(urlsplit(url).query)['SearchWord'][0]; queries.append(q)
            return '<a class="bo3" href="/shop/wproduct.aspx?ItemId=1">제목</a>'
        if 'Product/Search' in url:
            return '검색 결과가 없습니다'
        return detail('aladin', '1', '9781234567897')
    result = books.lookup_books('제목', '작가', '9780000000002', fetch_text=fetch)
    assert queries == ['9780000000002', '제목 작가']
    assert result[0]['isbn'] == '9781234567897'


def test_empty_isbn_does_not_hide_failed_title_search():
    def fetch(url):
        query = parse_qs(urlsplit(url).query)
        if '9780000000002' in (query.get('SearchWord') or query.get('query') or []):
            return '검색 결과가 없습니다'
        return '<html>blocked</html>'
    with pytest.raises(books.SourceError):
        books.lookup_books('제목', None, '9780000000002', fetch_text=fetch)


def test_isbn_requires_a_valid_checksum_and_normalizes_isbn10():
    assert books._isbn('9781234567897') == '9781234567897'
    assert books._isbn('9781234567890') is None          # wrong check digit
    assert books._isbn('1234567890123') is None          # not a 978/979 prefix
    assert books._isbn('ISBN 89-7059-001-3') == '9788970590011'
