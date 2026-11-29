import time
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone

import decision_store
import general_book_metadata as books
from library_server import create_app


def _store(tmp_path):
    house = tmp_path / "house"
    house.mkdir()
    state = tmp_path / ".dedup_state" / "dedup_decisions.sqlite3"
    with closing(decision_store.initialize_state_db(state)):
        pass
    return state, house


def _register(state, path):
    with closing(decision_store.connect_state_db(state)) as conn, decision_store.transaction(conn):
        row = decision_store.reconcile_file_metadata(conn, path, source="house")
        return row["file_id"]


def _epub(path):
    cover = b"\x89PNG\r\n\x1a\nbook cover fixture"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>')
        z.writestr("book.opf", """
            <package xmlns:dc="http://purl.org/dc/elements/1.1/">
              <metadata><dc:title>방주</dc:title><dc:creator>유키 하루오</dc:creator>
                <dc:identifier>urn:isbn:9791189571962</dc:identifier></metadata>
              <manifest><item id="cover" href="cover.png" media-type="image/png" properties="cover-image"/></manifest>
            </package>
        """)
        z.writestr("cover.png", cover)
    return cover


def _candidate(title, author, *, isbn=None, format="print"):
    return {
        "id": "aladin:" + str(isbn or 1), "source": "aladin",
        "url": "https://www.aladin.co.kr/shop/wproduct.aspx?ItemId=1",
        "title": title, "author": author, "isbn": isbn, "publisher": "출판사",
        "format": format, "classification": ["소설"],
        "cover_url": "https://image.aladin.co.kr/cover.jpg",
    }


def _wait(client, job_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{job_id}").get_json()["data"]
        if job["state"] in {"succeeded", "failed", "needs_review"}:
            assert job["state"] == "succeeded", job
            return job["result"]
        time.sleep(0.02)
    raise AssertionError("general book job did not finish")


def test_general_book_service_and_review_are_independent(tmp_path, monkeypatch):
    state, house = _store(tmp_path)
    for title in ("동명도서", "미발견", "회차연재 1-100 완결"):
        path = house / (title + ".txt")
        path.write_text(title)
        _register(state, path)
    path = house / "방주.epub"
    local_cover = _epub(path)
    epub_id = _register(state, path)
    with closing(decision_store.connect_state_db(state)) as conn, decision_store.transaction(conn):
        analysis = conn.execute("SELECT * FROM file_analysis WHERE catalog_query_title='동명도서'").fetchone()
        conn.execute(
            "INSERT INTO catalog_titles(title_key,display_title,query_title,normalizer_version) VALUES (?,?,?,?)",
            (analysis["core_title"], "동명도서", "동명도서", analysis["normalizer_version"]),
        )
        conn.executemany(
            "INSERT INTO catalog_platform_stats(title_key,platform,status) VALUES (?,?,'not_found')",
            [(analysis["core_title"], source) for source in ("series", "kakao", "novelpia")],
        )
    calls = []

    def lookup(title, author, isbn):
        calls.append(title)
        if title == "방주":
            assert isbn == "9791189571962"
            return [_candidate(title, "다른 작가", isbn="9791189571894"),
                    _candidate(title, "유키 하루오", isbn=isbn, format="ebook")]
        if title == "동명도서":
            return [_candidate(title, "첫 번째 저자"),
                    {**_candidate(title, "두 번째 저자"), "id": "aladin:2"}]
        return []

    monkeypatch.setattr(books, "lookup_books", lookup)
    monkeypatch.setattr(books, "_classifications_by_isbn", lambda isbn: ["KDC 833.6"])
    tmp = tmp_path / "temp"
    tmp.mkdir()
    app = create_app(state_db=state, house_dir=house, temp_dir=tmp,
                     project_root=tmp_path, runtime_dir=tmp_path / "runtime")
    client = app.test_client()
    service = "/api/services/general-book-metadata"
    assert client.get(service).get_json()["data"]["target_count"] == 3
    assert client.get("/api/general-books").get_json()["data"]["total"] == 0
    start = client.post(service + "/start", json={"source": "dashboard"})
    assert start.status_code == 202
    assert _wait(client, start.get_json()["data"]["job_id"])["outcome_counts"] == {
        "complete": 1, "not_found": 1, "review": 1,
    }
    assert sorted(calls) == sorted(["방주", "동명도서", "미발견"])
    assert client.get(service).get_json()["data"]["target_count"] == 0
    assert client.post(service + "/start", json={}).status_code == 409
    cover_response = client.get(f"/api/general-books/{epub_id}/cover")
    assert cover_response.mimetype == "image/png" and cover_response.data == local_cover
    catalog = client.get("/api/catalog?search=방주").get_json()["data"]["items"][0]
    metadata = catalog["files"][0]["general_book_metadata"]
    assert metadata["cover_url"].endswith("/cover") and metadata["kdc"] == "KDC 833.6"
    assert metadata["isbn"] == "9791189571962"

    row, = client.get("/api/general-books").get_json()["data"]["items"]
    assert row["title"] == "동명도서" and row["metadata"] is None
    selection = {"file_id": row["file_id"], "review_token": row["review_token"]}
    assert client.post("/api/general-books/review", json=selection).status_code == 400
    response = client.post("/api/general-books/review", json={**selection, "candidate_id": "aladin:2"})
    assert response.get_json()["data"]["metadata"]["author"] == "두 번째 저자"
    assert client.post("/api/general-books/review", json={**selection, "candidate_id": "aladin:1"}).status_code == 409
    missing, = client.get("/api/general-books?status=not_found").get_json()["data"]["items"]
    response = client.post("/api/general-books/recheck", json={
        "file_id": missing["file_id"], "review_token": missing["review_token"],
    })
    assert response.get_json()["data"]["status"] == "retry"
    start = client.post(service + "/start", json={})
    assert _wait(client, start.get_json()["data"]["job_id"])["outcome_counts"] == {"not_found": 1}
    assert calls.count("미발견") == 2 and calls.count("동명도서") == 1
    with closing(decision_store.connect_state_db_readonly(state)) as conn:
        assert [row["status"] for row in conn.execute("SELECT status FROM catalog_platform_stats")] == ["not_found"] * 3


def test_network_failure_backoff_and_changed_local_evidence(tmp_path):
    state, house = _store(tmp_path)
    path = house / "책.txt"
    path.write_text("본문")
    file_id = _register(state, path)
    clock = datetime(2026, 11, 26, tzinfo=timezone.utc)
    calls = []

    def lookup(*args):
        calls.append(args)
        if len(calls) == 1:
            raise TimeoutError()
        return []

    assert books.collect(state, house, now=lambda: clock, lookup=lookup)["outcome_counts"] == {"error": 1}
    assert books.collect(state, house, now=lambda: clock + timedelta(hours=1), lookup=lookup)["selected_files"] == 0
    assert books.collect(state, house, now=lambda: clock + timedelta(hours=3), lookup=lookup)["outcome_counts"] == {"not_found": 1}
    assert books.collect(state, house, now=lambda: clock + timedelta(days=30), lookup=lookup)["selected_files"] == 0
    with closing(decision_store.connect_state_db(state)) as conn, decision_store.transaction(conn):
        conn.execute("UPDATE file_analysis SET author=? WHERE file_id=?", ("새 확인 저자", file_id))
    assert books.preview(state)[0] == 1
    assert books.collect(state, house, now=lambda: clock, lookup=lookup)["outcome_counts"] == {"not_found": 1}
    assert calls[-1][1] == "새 확인 저자"


def test_numbered_txt_keeps_volume_in_search_and_review(tmp_path):
    state, house = _store(tmp_path)
    path = house / "토지 3권 [박경리].txt"
    path.write_text("본문")
    _register(state, path)

    def lookup(title, author, isbn):
        assert title == "토지 3"
        return [_candidate("토지", "박경리"), _candidate("토지 2", "박경리"),
                _candidate("토지 3(1부 3권)", "박경리", isbn="9788960532434")]

    assert books.collect(state, house, lookup=lookup)["outcome_counts"] == {"review": 1}
    row, = books.listing(state)["items"]
    assert row["title"] == "토지 3"
    assert [item["isbn"] for item in row["candidates"]] == ["9788960532434"]


def test_ctime_drift_allows_collection_review_and_cover(tmp_path):
    state, house = _store(tmp_path)
    path = house / "방주.epub"
    expected_cover = _epub(path)
    file_id = _register(state, path)
    with closing(decision_store.connect_state_db(state)) as conn, decision_store.transaction(conn):
        conn.execute("UPDATE files SET ctime_ns=ctime_ns-1000000 WHERE file_id=?", (file_id,))

    def lookup(title, author, isbn):
        return [_candidate(title, author, isbn=isbn, format="print")]

    assert books.collect(state, house, lookup=lookup)["outcome_counts"] == {"review": 1}
    row, = books.listing(state)["items"]
    confirmed = books.apply_review(state, house, file_id=file_id,
                                   review_token=row["review_token"], candidate_id=row["candidates"][0]["id"])
    assert confirmed["status"] == "complete"
    assert books.cover(state, house, file_id) == (expected_cover, "image/png")


def test_real_file_change_still_blocks_remote_lookup(tmp_path):
    state, house = _store(tmp_path)
    path = house / "책.txt"
    path.write_text("분석한 파일")
    _register(state, path)
    path.write_text("분석한 뒤 길이가 달라진 파일")

    def lookup(*args):
        raise AssertionError("changed files must not reach remote lookup")

    assert books.collect(state, house, lookup=lookup)["outcome_counts"] == {"error": 1}
    row, = books.listing(state, status="error")["items"]
    assert "인덱스를 갱신" in row["reason"]
