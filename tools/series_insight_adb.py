"""Collect Series Insight keywords through the logged-in Android app."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import http.client
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fcntl
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
import xml.etree.ElementTree as ET

import decision_store
import platform_catalog
from project_paths import STATE_DB


PACKAGE = "com.nhn.android.nbooks"
SERIES_HOSTS = {"series.naver.com", "m.series.naver.com"}
MOBILE_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36"
)
HIGHLIGHT_END_LABELS = {"결정적 한 컷", "결정적 한 끗"}
INFO_END_LABELS = {
    "작가", "출판사", "연령등급", "공지사항",
    "이용안내", "이용 안내", "네이버웹툰(유) 사업자 정보",
}
SOURCE = "series_android_insight"
SCAN_VERSION = 2
BOUND_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
TERMINAL = {"collected", "no_tags"}
INTERRUPTED = {"adb_command_failed", "app_screen_unavailable", "login_required"}
ADB_ATTEMPTS = 3
ADB_RECONNECT_SECONDS = 120


class CollectionError(RuntimeError):
    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


class ADBCommandError(CollectionError):
    def __init__(self, command: str, reason: str) -> None:
        super().__init__("adb_command_failed")
        self.detail = f"{command}: {reason}"


@dataclass(frozen=True)
class Target:
    title_key: str
    product_no: str
    title: str


@dataclass(frozen=True)
class WebIdentity:
    content_id: str
    title: str


def clean(text: str | None) -> str:
    return " ".join((text or "").replace("\u200b", "").split())


def valid_id(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,9}", value))


class SeriesPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: set[str] = set()
        self.titles: set[str] = set()
        self.content_ids: set[str] = set()
        self.launch_ids: set[str] = set()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "link" and a.get("rel") == "canonical" and a.get("href"):
            self.urls.add(a["href"])
        if tag == "meta" and a.get("property") == "og:title" and a.get("content"):
            self.titles.add(clean(a["content"]))
        if tag == "meta" and a.get("name") == "nlog" and a.get("data-nlog-params"):
            try:
                record = json.loads(a["data-nlog-params"])
            except ValueError:
                return
            if isinstance(record, dict) and record.get("content_id_origin") == "title_no":
                content_id = str(record.get("content_id", ""))
                if valid_id(content_id):
                    self.content_ids.add(content_id)
        if tag == "a":
            for match in re.finditer(r"\bBookStoreAppLauncher\.launchEndDetail\(([0-9]+),", a.get("class") or ""):
                if valid_id(match[1]):
                    self.launch_ids.add(match[1])


def matches_product(url: str, product_no: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https" and parsed.hostname in SERIES_HOSTS
        and parsed.path == "/novel/detail.series"
        and parse_qs(parsed.query).get("productNo") == [product_no]
    )


def parse_identity(page: str, target: Target) -> WebIdentity:
    parsed = SeriesPage()
    parsed.feed(page)
    if len(parsed.urls) != 1 or not matches_product(next(iter(parsed.urls)), target.product_no):
        raise CollectionError("web_product_mismatch")
    if len(parsed.titles) != 1:
        raise CollectionError("web_title_missing")
    title = next(iter(parsed.titles))
    if not platform_catalog.titles_match(target.title, title):
        raise CollectionError("web_title_mismatch")
    content_ids = parsed.content_ids
    if parsed.launch_ids and parsed.launch_ids != content_ids:
        raise CollectionError("web_content_id_conflict")
    if len(content_ids) != 1:
        raise CollectionError("web_content_id_missing")
    return WebIdentity(next(iter(content_ids)), title)


def fetch_identity(target: Target) -> WebIdentity:
    if not valid_id(target.product_no):
        raise CollectionError("invalid_product_no")
    url = f"https://m.series.naver.com/novel/detail.series?productNo={target.product_no}"
    request = Request(url, headers={"User-Agent": MOBILE_USER_AGENT})
    with urlopen(request, timeout=12) as response:
        if not matches_product(response.geturl(), target.product_no):
            raise CollectionError("web_product_redirect")
        try:
            page = response.read(2_000_001)
        except http.client.HTTPException as exc:
            raise CollectionError("web_page_incomplete") from exc
        if len(page) > 2_000_000:
            raise CollectionError("web_page_too_large")
        try:
            text = page.decode(response.headers.get_content_charset() or "utf-8")
        except LookupError:
            text = page.decode("utf-8", "replace")
        return parse_identity(text, target)


def bounds(node: ET.Element) -> tuple[int, int, int, int] | None:
    match = BOUND_RE.fullmatch(node.get("bounds", ""))
    if not match:
        return None
    x1, y1, x2, y2 = map(int, match.groups())
    return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


def label(node: ET.Element) -> str:
    return clean(node.get("text") or node.get("content-desc"))


def app_nodes(root: ET.Element) -> list[ET.Element]:
    return [node for node in root.iter("node") if node.get("package") == PACKAGE and bounds(node)]


def title_names(title: str) -> set[str]:
    # Distinguish explicitly named editions. The app sometimes moves exclusive
    # publication badges out of the accessible title.
    badge = re.compile(r"\s*\[(독점|시리즈에디션)\]\s*$")
    return {clean(title), clean(badge.sub("", title))}


def app_title_matches(nodes: list[ET.Element], title: str) -> bool:
    if not any(label(node) == "작품 정보" for node in nodes):
        return False
    names = title_names(title)
    for node in nodes:
        value = label(node)
        if value in names:
            return True
        if node.get("content-desc") and any(
            value.startswith(name + " 노블 ") for name in names
        ):
            return True
    return False


def info_tab_selected(nodes: list[ET.Element]) -> bool:
    return any(
        node.get("selected") == "true"
        and (label(node) == "작품 정보" or any(label(child) == "작품 정보" for child in node))
        for node in nodes
    )


def keyword_line(value: str) -> tuple[str, ...]:
    if not value.startswith("#"):
        return ()
    parts = [part.strip() for part in value.split("#")[1:]]
    if not 1 <= len(parts) <= 30 or any(not part or len(part) > 50 for part in parts):
        return ()
    return tuple(dict.fromkeys(parts))


@dataclass
class WorkTagScan:
    saw_card: bool = False
    saw_highlight: bool = False
    in_highlight: bool = False
    info_tags: dict[str, None] = field(default_factory=dict)
    insight_tags: dict[str, None] = field(default_factory=dict)

    def read(self, root: ET.Element) -> dict | None:
        panel_nodes = {
            child
            for panel in app_nodes(root)
            if panel.get("scrollable") == "true"
            for child in panel.iter("node")
        }
        in_info_body = False
        for node in app_nodes(root):
            value = label(node)
            if value == "작품 정보":
                in_info_body = True
            if not in_info_body or node not in panel_nodes:
                continue
            if value == "인사이트 뷰":
                self.saw_card = True
                self.in_highlight = False
            elif self.saw_card and value == "미리 보는 하이라이트":
                self.saw_highlight = True
                self.in_highlight = True
            elif value in HIGHLIGHT_END_LABELS:
                self.in_highlight = False
            elif value in INFO_END_LABELS:
                if self.saw_card and not self.saw_highlight:
                    raise CollectionError("insight_structure_unknown")
                tags = list(dict.fromkeys([*self.info_tags, *self.insight_tags]))
                return {
                    "status": "collected" if tags else "no_tags",
                    "tags": tags,
                    "info_tags": list(self.info_tags),
                    "insight_tags": list(self.insight_tags),
                    "has_insight": self.saw_card,
                }
            elif not self.saw_card and node.get("clickable") == "true":
                # The ordinary tags are selectable chips. Plain hashtags in
                # the synopsis are part of the description.
                tokens = keyword_line(value)
                if len(tokens) == 1:
                    self.info_tags.setdefault(tokens[0])
            elif self.in_highlight and node.get("clickable") != "true":
                for tag in keyword_line(value):
                    self.insight_tags.setdefault(tag)
        return None


class Phone:
    def __init__(self, adb: str, serial: str) -> None:
        self.command = [adb, "-s", serial]
        self.dump_path = f"/data/local/tmp/series-insight-{uuid4().hex}.xml"

    def run(self, *arguments: str, timeout: int = 12) -> str:
        command = " ".join(arguments[:3] if arguments[0] == "shell" else arguments[:2])
        try:
            result = subprocess.run(
                [*self.command, *arguments], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise ADBCommandError(command, f"timeout {timeout}s") from exc
        if result.returncode:
            reason = next((reason for reason in ("unauthorized", "offline", "not found")
                           if reason in result.stderr.lower()), f"exit {result.returncode}")
            raise ADBCommandError(command, reason)
        return result.stdout

    def wait_for_device(self) -> None:
        self.run("wait-for-device", timeout=ADB_RECONNECT_SECONDS)

    def tree(self) -> ET.Element:
        message = self.run("shell", "uiautomator", "dump", self.dump_path, timeout=15)
        if self.dump_path not in message:
            raise ADBCommandError("shell uiautomator dump", "no screen dump")
        raw = self.run("exec-out", "cat", self.dump_path)
        # Delete after reading so a later failed dump cannot reuse this screen.
        self.run("shell", "rm", "-f", self.dump_path)
        try:
            return ET.fromstring(raw)
        except ET.ParseError as exc:
            # A truncated dump is a transient screen read, retried like one.
            raise CollectionError("app_screen_unavailable") from exc

    def open_work(self, content_id: str) -> None:
        if not valid_id(content_id):
            raise CollectionError("invalid_content_id")
        # ``adb shell`` re-joins its arguments for the device shell: quote the URI.
        output = self.run(
            "shell", "am", "start", "-W", "-a", "android.intent.action.VIEW",
            "-d", shlex.quote(f"naverbooks://titleend?contentId={content_id}"), "-p", PACKAGE,
        )
        if "Status: ok" not in output:
            raise CollectionError("app_open_failed")

    def tap(self, node: ET.Element) -> None:
        x1, y1, x2, y2 = bounds(node)
        self.run("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))

    def scroll(self, nodes: list[ET.Element]) -> None:
        x1, y1, x2, y2 = max((bounds(node) for node in nodes), key=lambda b: (b[2]-b[0])*(b[3]-b[1]))
        x = str((x1 + x2) // 2)
        height = y2 - y1
        self.run("shell", "input", "swipe", x, str(y1 + int(height * 0.82)),
                 x, str(y1 + int(height * 0.46)), "450")

    def remove_dump(self) -> None:
        try:
            self.run("shell", "rm", "-f", self.dump_path)
        except ADBCommandError:
            pass


def safe_app_nodes(root: ET.Element) -> list[ET.Element]:
    nodes = app_nodes(root)
    values = {label(node) for node in nodes}
    if "네이버로 로그인" in values or "네이버 아이디로 로그인을 진행합니다." in values:
        raise CollectionError("login_required")
    if "작품이 존재하지 않습니다." in values:
        raise CollectionError("app_work_unavailable")
    if not nodes:
        raise CollectionError("app_screen_unavailable")
    return nodes


def collect_work(phone: Phone, identity: WebIdentity) -> dict:
    phone.open_work(identity.content_id)
    for _ in range(3):
        nodes = safe_app_nodes(phone.tree())
        if app_title_matches(nodes, identity.title):
            break
    else:
        raise CollectionError("app_title_unverified")
    phone.tap(next(node for node in nodes if label(node) == "작품 정보"))
    scan = WorkTagScan()
    for _ in range(9):
        root = phone.tree()
        nodes = safe_app_nodes(root)
        if not app_title_matches(nodes, identity.title):
            raise CollectionError("app_title_changed")
        if not info_tab_selected(nodes):
            raise CollectionError("info_tab_unverified")
        result = scan.read(root)
        if result is not None:
            return result
        phone.scroll(nodes)
    raise CollectionError("insight_scan_incomplete")


def collect_with_recovery(phone: Phone, identity: WebIdentity, log) -> dict:
    for attempt in range(1, ADB_ATTEMPTS + 1):
        try:
            return collect_work(phone, identity)
        except CollectionError as exc:
            if attempt == ADB_ATTEMPTS or exc.status not in {"adb_command_failed", "app_screen_unavailable"}:
                raise
            detail = exc.detail if isinstance(exc, ADBCommandError) else exc.status
            log(f"retry {attempt + 1}/{ADB_ATTEMPTS} 대기 ({detail})")
            phone.wait_for_device()
            phone.remove_dump()
            time.sleep(1)


def select_targets(state_db: Path, product_numbers: list[str]) -> list[Target]:
    # sqlite3's context manager does not close; a long batch must not pin a read snapshot.
    with closing(decision_store.connect_state_db_readonly(state_db)) as conn:
        sql = """
            SELECT title_key, remote_id, remote_title
            FROM catalog_platform_stats
            WHERE platform='series' AND status='ok'
              AND remote_id IS NOT NULL AND remote_title IS NOT NULL
        """
        if product_numbers:
            sql += f" AND remote_id IN ({','.join('?' for _ in product_numbers)})"
        rows = conn.execute(sql + " ORDER BY title_key", product_numbers).fetchall()
        return [Target(row["title_key"], row["remote_id"], row["remote_title"]) for row in rows]


def read_existing(output) -> dict[tuple[str, str], dict]:
    records = {}
    for line in output:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if record["source"] != SOURCE:
                raise ValueError("unexpected output source")
            records[record["title_key"], record["product_no"]] = record
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("output is not a Series Insight JSONL file") from exc
    return records


def needs_collection(previous: dict | None, retry_unresolved: bool) -> bool:
    if previous is None:
        return True
    if previous.get("scan_version") != SCAN_VERSION:
        # An old result never checked ordinary tags, even when it found insight.
        return True
    status = previous.get("status")
    return status in INTERRUPTED or (retry_unresolved and status not in TERMINAL)


@contextmanager
def hold_phone(serial: str):
    name = hashlib.sha256(serial.encode()).hexdigest()[:16]
    path = Path(tempfile.gettempdir()) / f"file-check-series-{name}.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    if os.fstat(descriptor).st_uid != os.getuid():
        os.close(descriptor)
        raise SystemExit("The device lock file belongs to another user.")
    with os.fdopen(descriptor, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("This device is already collecting Series Insight tags.")
        yield


def batch(args, targets: list[Target]) -> int:
    args.output.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW
    with hold_phone(args.serial), os.fdopen(os.open(args.output, flags, 0o600), "a+", encoding="utf-8") as output:
        fcntl.flock(output, fcntl.LOCK_EX | fcntl.LOCK_NB)
        output.seek(0)
        existing = read_existing(output)
        pending = []
        for row in targets:
            previous = existing.get((row.title_key, row.product_no))
            if needs_collection(previous, args.retry_unresolved):
                pending.append(row)
        if args.limit is not None:
            pending = pending[:args.limit]
        phone = Phone(args.adb, args.serial)
        if pending:
            try:
                phone.wait_for_device()
            except ADBCommandError as exc:
                raise SystemExit(f"ADB device is unavailable ({exc.detail}).") from exc
        results = Counter()
        try:
            for index, target in enumerate(pending, 1):
                start = time.monotonic()
                title = json.dumps(target.title, ensure_ascii=False)
                prefix = f"{index}/{len(pending)} {target.product_no} {title}"
                item = {
                    "source": SOURCE, "scan_version": SCAN_VERSION,
                    **asdict(target), "status": "error", "tags": None,
                }
                try:
                    identity = fetch_identity(target)
                    item.update(content_id=identity.content_id, verified_title=identity.title)
                    item.update(collect_with_recovery(
                        phone, identity, lambda message: print(f"{prefix} {message}", flush=True),
                    ))
                except CollectionError as exc:
                    item["status"] = exc.status
                    if isinstance(exc, ADBCommandError):
                        item["error_detail"] = exc.detail
                except (OSError, UnicodeError, ValueError, ET.ParseError, subprocess.TimeoutExpired) as exc:
                    item["error_type"] = type(exc).__name__
                    if isinstance(exc, HTTPError):
                        item["http_status"] = exc.code
                item["seconds"] = round(time.monotonic() - start, 2)
                item["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                output.write(json.dumps(item, ensure_ascii=False) + "\n")
                output.flush()
                results[item["status"]] += 1
                details = item["status"]
                if details in TERMINAL:
                    details += f" 일반={len(item['info_tags'])} 인사이트={len(item['insight_tags'])}"
                elif "error_detail" in item:
                    details += f" ({item['error_detail']})"
                elif "error_type" in item:
                    details += f" {item['error_type']}"
                    if "http_status" in item:
                        details += f" HTTP {item['http_status']}"
                print(f"{prefix} {details} ({item['seconds']}s)", flush=True)
                if item["status"] in INTERRUPTED:
                    break
                if index < len(pending):
                    if item["status"] in TERMINAL:
                        try:
                            phone.run("shell", "input", "keyevent", "KEYCODE_BACK")
                        except ADBCommandError as exc:
                            print(f"{prefix} 뒤로가기 실패 ({exc.detail}), 다음 작품 링크로 계속", flush=True)
                    time.sleep(args.delay)
        finally:
            phone.remove_dump()
        print(json.dumps({"planned": len(pending), "results": dict(results)}, ensure_ascii=False))
        return 0 if sum(results.values()) == len(pending) and not (set(results) - TERMINAL) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True, help="ADB device serial")
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--state-db", type=Path, default=STATE_DB)
    parser.add_argument("--output", type=Path, required=True, help="Private JSONL path")
    parser.add_argument("--product-no", action="append", default=[])
    parser.add_argument("--limit", type=int, help="Maximum works to attempt this run")
    parser.add_argument("--all", action="store_true", help="Select all successful Series rows")
    parser.add_argument("--retry-unresolved", action="store_true")
    parser.add_argument("--delay", type=float, default=1.0)
    args = parser.parse_args()
    if not (args.product_no or args.limit or args.all):
        parser.error("choose --product-no, --limit, or --all")
    if args.limit is not None and args.limit <= 0 or not 0.5 <= args.delay <= 60:
        parser.error("--limit must be positive and --delay between 0.5 and 60 seconds")
    if not all(valid_id(number) for number in args.product_no):
        parser.error("invalid --product-no")
    targets = select_targets(args.state_db, args.product_no)
    missing = set(args.product_no) - {row.product_no for row in targets}
    if missing:
        parser.error(f"no successful Series row for {', '.join(sorted(missing))}")
    return batch(args, targets)


if __name__ == "__main__":
    raise SystemExit(main())
