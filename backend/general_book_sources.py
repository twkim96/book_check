"""Read EPUB metadata and collect public bookstore candidates without persistence."""
from __future__ import annotations

import json
import posixpath
import re
import urllib.parse
import urllib.request
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

_XML_LIMIT = 2 * 1024 * 1024
_COVER_LIMIT = 10 * 1024 * 1024
_HTTP_LIMIT = 4 * 1024 * 1024
_TIMEOUT = 10


class SourceError(RuntimeError):
    """A bookstore could not provide a reliable search response."""


def _xml(data):
    if re.search(br'<!\s*(?:DOCTYPE|ENTITY)\b', data, re.I):
        raise ValueError('EPUB XML declarations with entities are not supported')
    return ET.fromstring(data)


def _read_member(z, name, limit):
    infos = [i for i in z.infolist() if i.filename == name]
    if len(infos) != 1 or infos[0].file_size > limit:
        raise ValueError('missing, duplicate, or oversized EPUB resource')
    with z.open(infos[0]) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError('oversized EPUB resource')
    return data


def _local(tag):
    return tag.rsplit('}', 1)[-1]


def _resource_path(base, href):
    p = urllib.parse.urlsplit(href)
    if p.scheme or p.netloc or p.query or p.fragment:
        raise ValueError('invalid EPUB resource path')
    path = posixpath.normpath(posixpath.join(base, urllib.parse.unquote(p.path)))
    if path.startswith('/') or path == '..' or path.startswith('../') or '\\' in path:
        raise ValueError('invalid EPUB resource path')
    return path


def _epub(z):
    container = _xml(_read_member(z, 'META-INF/container.xml', _XML_LIMIT))
    rootfiles = [e.get('full-path') for e in container.iter() if _local(e.tag) == 'rootfile' and e.get('full-path')]
    if not rootfiles:
        raise ValueError('EPUB has no package')
    opfpath = _resource_path('', rootfiles[0])
    root = _xml(_read_member(z, opfpath, _XML_LIMIT))
    metadata = next((e for e in root if _local(e.tag) == 'metadata'), None)
    if metadata is None:
        raise ValueError('EPUB has no metadata')
    manifest = next((e for e in root if _local(e.tag) == 'manifest'), None)
    items = list(manifest) if manifest is not None else []
    cover_id = next((e.get('content') for e in metadata if _local(e.tag) == 'meta' and e.get('name', '').lower() == 'cover'), None)
    cover = next((e for e in items if 'cover-image' in e.get('properties', '').split()), None)
    if cover is None and cover_id:
        cover = next((e for e in items if e.get('id') == cover_id), None)
    cover_info = None
    if cover is not None and cover.get('href') and cover.get('media-type', '').lower() in ('image/jpeg', 'image/png', 'image/gif', 'image/webp'):
        name = _resource_path(posixpath.dirname(opfpath), cover.get('href'))
        data = _read_member(z, name, _COVER_LIMIT)
        cover_info = (data, cover.get('media-type').lower())
    def values(name):
        return [' '.join(''.join(e.itertext()).split()) for e in metadata if _local(e.tag) == name and ''.join(e.itertext()).strip()]
    def one(name):
        return next(iter(values(name)), None)
    creators = [e for e in metadata if _local(e.tag) == 'creator']
    refinements = {e.get('refines', '').lstrip('#'): (e.text or '').strip().lower() for e in metadata if _local(e.tag) == 'meta' and e.get('property') == 'role'}
    def role(e):
        return next((v.lower() for k, v in e.attrib.items() if _local(k) == 'role'), refinements.get(e.get('id'), ''))
    def names(translator):
        return ', '.join(' '.join(''.join(e.itertext()).split()) for e in creators if (role(e) in ('trl', 'translator')) == translator and ''.join(e.itertext()).strip()) or None
    identifiers = values('identifier')
    isbn = next((v for v in identifiers if _isbn(v)), None)
    return {'title': one('title'), 'author': names(False), 'translator': names(True), 'publisher': one('publisher'), 'isbn': _isbn(isbn) if isbn else None, 'description': one('description'), 'classification': values('subject'), 'has_cover': cover_info is not None}, cover_info


def read_epub_metadata(path):
    """Read from a path or an already-open seekable binary file."""
    with zipfile.ZipFile(path) as z:
        return _epub(z)[0]


def read_epub_cover(path):
    """Return cover bytes and MIME type, or None; accepts a path or binary file."""
    with zipfile.ZipFile(path) as z:
        return _epub(z)[1]


def _isbn(value):
    """A checksum-valid ISBN as ISBN-13 (ISBN-10 is converted), else None."""
    s = re.sub(r'(?i)^\s*(?:urn:)?isbn(?:-1[03])?\s*:?\s*', '', value or '')
    s = re.sub(r'[\s-]', '', s).upper()
    if re.fullmatch(r'\d{9}[\dX]', s):
        if sum((10 - n) * (10 if c == 'X' else int(c)) for n, c in enumerate(s)) % 11:
            return None
        base = '978' + s[:-1]
        return base + str(-sum(int(c) * (1 + 2 * (n % 2)) for n, c in enumerate(base)) % 10)
    if re.fullmatch(r'97[89]\d{10}', s) and sum(int(c) * (1 + 2 * (n % 2)) for n, c in enumerate(s)) % 10 == 0:
        return s
    return None


def _canonical(source, link):
    base = 'https://www.aladin.co.kr/' if source == 'aladin' else 'https://www.yes24.com/'
    p = urllib.parse.urlsplit(urllib.parse.urljoin(base, link))
    hosts = ('www.aladin.co.kr', 'aladin.co.kr') if source == 'aladin' else ('www.yes24.com', 'yes24.com')
    if p.scheme not in ('http', 'https') or p.hostname not in hosts or p.username or p.password or p.port not in (None, 80, 443):
        return None
    if source == 'aladin' and p.path.lower() == '/shop/wproduct.aspx':
        ids = [v for k, v in urllib.parse.parse_qsl(p.query) if k.lower() == 'itemid' and v.isdigit()]
        return f'https://www.aladin.co.kr/shop/wproduct.aspx?ItemId={ids[0]}' if len(ids) == 1 else None
    match = re.fullmatch(r'/product/goods/(\d+)/?', p.path, re.I) if source == 'yes24' else None
    return f'https://www.yes24.com/product/goods/{match.group(1)}' if match else None


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urllib.parse.urlsplit(newurl)
        if p.scheme != 'https' or p.hostname not in ('www.aladin.co.kr', 'www.yes24.com') or p.username or p.password or p.port not in (None, 443):
            raise SourceError('unsafe redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_text(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; BookMetadata/1.0)'})
    with urllib.request.build_opener(_SafeRedirect()).open(req, timeout=_TIMEOUT) as response:
        data = response.read(_HTTP_LIMIT + 1)
        if len(data) > _HTTP_LIMIT:
            raise SourceError('oversized bookstore response')
        charset = response.headers.get_content_charset() or 'utf-8'
        return data.decode(charset, errors='replace')


class _Page(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.source, self.links, self.scripts, self.meta = source, [], [], {}
        self.stack, self.capture, self.script = [], None, None
        self.yes_list = False

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == 'ul' and d.get('id') == 'yesSchList':
            self.yes_list = True
        inside = any(x[1] for x in self.stack) or d.get('id') == 'yesSchList'
        if tag not in ('area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'):
            self.stack.append((tag, inside))
        if tag == 'a' and (('bo3' in d.get('class', '').split() and self.source == 'aladin') or ('gd_name' in d.get('class', '').split() and self.source == 'yes24' and inside)):
            url = _canonical(self.source, d.get('href', ''))
            if url:
                self.capture = [url, '']
        if tag == 'script' and d.get('type', '').lower() == 'application/ld+json':
            self.script = ''
        if tag == 'meta':
            key = (d.get('property') or d.get('name') or '').lower()
            self.meta[key] = d.get('content', '')

    def handle_endtag(self, tag):
        if tag == 'a' and self.capture:
            self.links.append(tuple(self.capture)); self.capture = None
        if tag == 'script' and self.script is not None:
            self.scripts.append(self.script); self.script = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]; break

    def handle_data(self, data):
        if self.capture is not None:
            self.capture[1] += data
        if self.script is not None:
            self.script += data


def _book_objects(obj):
    if isinstance(obj, list):
        for value in obj:
            yield from _book_objects(value)
    elif isinstance(obj, dict):
        typ = obj.get('@type', [])
        if 'Book' in ([typ] if isinstance(typ, str) else typ if isinstance(typ, list) else []):
            yield obj
        if '@graph' in obj:
            yield from _book_objects(obj['@graph'])


def _name(value):
    if isinstance(value, list):
        return ', '.join(filter(None, (_name(x) for x in value))) or None
    if isinstance(value, dict):
        return _name(value.get('name'))
    return ' '.join(value.split()) or None if isinstance(value, str) else None


def _detail(source, url, html):
    page = _Page(source); page.feed(html)
    books = []
    for raw in page.scripts:
        try:
            books.extend(_book_objects(json.loads(raw)))
        except (ValueError, TypeError):
            continue
    book = next((b for b in books if _name(b.get('name'))), None)
    if not book:
        raise SourceError(f'{source} detail lacks Book metadata')
    examples = book.get('workExample') or []
    if isinstance(examples, dict): examples = [examples]
    example = next((x for x in examples if isinstance(x, dict)), {})
    isbn = _isbn(book.get('isbn') if isinstance(book.get('isbn'), str) else '') or _isbn(example.get('isbn') if isinstance(example.get('isbn'), str) else '') or _isbn(page.meta.get('books:isbn')) or _isbn(page.meta.get('og:barcode'))
    fmt = str(book.get('bookFormat') or example.get('bookFormat') or '').lower()
    fmt = 'ebook' if 'ebook' in fmt else 'print' if any(x in fmt for x in ('paperback', 'hardcover', 'hardback', 'print')) else None
    if fmt is None and source == 'aladin':
        if page.meta.get('title', '').startswith('[전자책]'):
            fmt = 'ebook'
        elif page.meta.get('books:isbn'):
            fmt = 'print'
    genre = book.get('genre') or []
    genre = genre if isinstance(genre, list) else genre.split(',') if isinstance(genre, str) else []
    image = book.get('image'); image = image.get('url') or image.get('contentUrl') if isinstance(image, dict) else image
    if not isinstance(image, str) or urllib.parse.urlsplit(image).scheme != 'https' or urllib.parse.urlsplit(image).hostname not in ('image.aladin.co.kr', 'image.yes24.com'):
        image = None
    ident = url.rsplit('=', 1)[-1] if source == 'aladin' else url.rsplit('/', 1)[-1]
    return {'id': f'{source}:{ident}', 'source': source, 'url': url, 'title': _name(book.get('name')), 'author': _name(book.get('author')), 'translator': _name(book.get('translator')), 'publisher': _name(book.get('publisher')), 'isbn': isbn, 'cover_url': image, 'classification': [x.strip() for x in genre if isinstance(x, str) and x.strip()], 'description': _name(book.get('description')), 'format': fmt}


def lookup_books(title, author, isbn, *, fetch_text=_fetch_text, limit=5):
    """Search ISBN first, then title/author and title; raise SourceError on unreliable results."""
    if limit <= 0:
        return []
    title = (title or '').strip(); author = (author or '').strip(); isbn = _isbn(isbn)
    queries = list(dict.fromkeys(q for q in (isbn, f'{title} {author}'.strip() if title and author else None, title) if q))
    if not queries:
        return []
    errors = []
    reliable = False
    for query in queries:
        reliable = False
        for source in ('aladin', 'yes24'):
            params = {'SearchTarget': 'All', 'SearchWord': query} if source == 'aladin' else {'domain': 'ALL', 'query': query}
            base = 'https://www.aladin.co.kr/search/wsearchresult.aspx?' if source == 'aladin' else 'https://www.yes24.com/Product/Search?'
            try:
                html = fetch_text(base + urllib.parse.urlencode(params))
                page = _Page(source); page.feed(html)
                empty = bool(re.search(r'검색\s*결과(?:가|는)?\s*(?:없|존재하지 않)', html))
                if not page.links and not empty and not (source == 'yes24' and page.yes_list):
                    raise SourceError(f'{source} search structure unavailable')
                norm = lambda s: re.sub(r'[^\w]', '', s).casefold()
                links = []
                for url, text in page.links:
                    if query != isbn and title and norm(title) not in norm(text):
                        continue
                    if url not in links:
                        links.append(url)
                results = []
                failures = []
                for url in links[:min(max(limit * 2, 5), 10)]:
                    try:
                        result = _detail(source, url, fetch_text(url))
                        if query != isbn or result['isbn'] == isbn:
                            results.append(result)
                    except Exception as exc:
                        failures.append(exc)
                    if len(results) >= limit:
                        break
                if results:
                    return results
                if failures:
                    raise SourceError(f'{source} detail unavailable') from failures[0]
                reliable = True
            except Exception as exc:
                errors.append(exc)
                continue
        # A later broader query can recover from earlier query failures.
    if errors and not reliable:
        raise SourceError('book search could not be answered reliably') from errors[-1]
    return []
