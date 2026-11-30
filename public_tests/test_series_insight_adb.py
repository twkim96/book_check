import subprocess
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from tools import series_insight_adb as collect


WORK = collect.Target("fixture", "700001", "테스트 작품 [독점]")


def public_detail(*, web_id="700001", content_id="400001", launch_id="400001"):
    return f"""
        <link rel="canonical" href="https://series.naver.com/novel/detail.series?productNo={web_id}">
        <meta property="og:title" content="테스트 작품 [독점]">
        <meta name="nlog" data-nlog-params='{{"content_id_origin":"title_no","content_id":"{content_id}"}}'>
        <a class="area_link_inner BookStoreAppLauncher.launchEndDetail({launch_id},false)">앱에서 보기</a>
    """


def screen(*labels):
    root = ET.Element("hierarchy")
    for value in labels:
        ET.SubElement(root, "node", {
            "package": collect.PACKAGE, "bounds": "[1,1][30,30]", "text": value,
        })
    return root


def test_maps_verified_web_id_to_distinct_app_id():
    assert collect.parse_identity(public_detail(), WORK) == collect.WebIdentity(
        "400001", "테스트 작품 [독점]",
    )
    with pytest.raises(collect.CollectionError, match="web_product_mismatch"):
        collect.parse_identity(public_detail(web_id="700002"), WORK)
    with pytest.raises(collect.CollectionError, match="web_content_id_conflict"):
        collect.parse_identity(public_detail(launch_id="400002"), WORK)


def info_screen(*labels, clickable=()):
    root = screen("작품 정보")
    panel = ET.SubElement(root, "node", {
        "package": collect.PACKAGE, "bounds": "[1,1][30,30]", "scrollable": "true",
    })
    panel.extend(screen(*labels))
    for node in panel:
        if node.get("text") in clickable:
            node.set("clickable", "true")
    return root


def test_collects_ordinary_chips_without_an_insight_card():
    root = info_screen(
        "#판무회귀물", "#전문직판무", "#성장판무", "#책소개", "작가", "#공지",
        clickable=("#판무회귀물", "#전문직판무", "#성장판무", "#공지"),
    )
    root.append(screen("#패널밖태그")[0])
    assert collect.WorkTagScan().read(root) == {
        "status": "collected",
        "tags": ["판무회귀물", "전문직판무", "성장판무"],
        "info_tags": ["판무회귀물", "전문직판무", "성장판무"],
        "insight_tags": [],
        "has_insight": False,
    }


def test_combines_ordinary_and_insight_tags_across_screens():
    scan = collect.WorkTagScan()
    initial = info_screen("#성장물", "#소개태그", "인\u200b사이트\xa0뷰", "미리 보는 하이라이트",
                          clickable=("#성장물",))
    assert scan.read(initial) is None
    second = info_screen("#환\u200b생물\xa0#성장물 #환생물", "작가")
    assert scan.read(second) == {
        "status": "collected",
        "tags": ["성장물", "환생물"],
        "info_tags": ["성장물"],
        "insight_tags": ["환생물", "성장물"],
        "has_insight": True,
    }


def test_requires_end_of_info_before_returning_no_tags():
    scan = collect.WorkTagScan()
    assert scan.read(info_screen("#책소개")) is None
    assert scan.read(info_screen("작가"))["status"] == "no_tags"


@pytest.mark.parametrize("old_status", ["collected", "no_insight", "insight_no_keywords"])
def test_resume_rechecks_old_results_that_skipped_ordinary_tags(old_status):
    assert collect.needs_collection({"status": old_status}, retry_unresolved=False)
    assert not collect.needs_collection({"status": "no_tags", "scan_version": collect.SCAN_VERSION},
                                        retry_unresolved=True)


def test_requires_selected_work_info_and_same_title():
    root = screen("작품 정보", "테스트 작품")
    assert collect.app_title_matches(collect.app_nodes(root), WORK.title)
    assert not collect.info_tab_selected(collect.app_nodes(root))
    root[0].set("selected", "true")
    assert collect.info_tab_selected(collect.app_nodes(root))
    assert not collect.app_title_matches(collect.app_nodes(root), "다른 작품")


@pytest.mark.parametrize("reconnects", [True, False])
def test_batch_recovers_adb_or_preserves_retryable_checkpoint(tmp_path, monkeypatch, capsys, reconnects):
    commands = []

    def fake_adb(argv, **kwargs):
        command = tuple(argv[3:])
        commands.append(command)
        if command == ("shell", "am", "start") and commands.count(command) == 1:
            return subprocess.CompletedProcess(argv, 1, "", "error: device offline")
        if command == ("wait-for-device",) and commands.count(command) == 2 and not reconnects:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    def scan(phone, identity):
        phone.run("shell", "am", "start")
        return collect.WorkTagScan().read(info_screen("작가"))

    monkeypatch.setattr(collect.subprocess, "run", fake_adb)
    monkeypatch.setattr(collect.time, "sleep", lambda _: None)
    monkeypatch.setattr(collect, "fetch_identity", lambda row: collect.WebIdentity("400001", row.title))
    monkeypatch.setattr(collect, "collect_work", scan)
    args = SimpleNamespace(output=tmp_path / "tags.jsonl", serial=f"fixture-{tmp_path.name}",
                           adb="fake-adb", retry_unresolved=False, limit=None, delay=1)
    following = collect.Target("following", "700002", "다음 작품")
    exit_code = collect.batch(args, [WORK, following])
    with args.output.open() as output:
        records = collect.read_existing(output)
    assert '"테스트 작품 [독점]" retry 2/3 대기 (shell am start: offline)' in capsys.readouterr().out
    assert len(args.output.read_text().splitlines()) == len(records)
    first = records[WORK.title_key, WORK.product_no]
    if reconnects:
        assert exit_code == 0
        assert first["status"] == records[following.title_key, following.product_no]["status"] == "no_tags"
        assert not collect.needs_collection(first, retry_unresolved=False)
    else:
        assert exit_code == 1
        assert first["status"] == "adb_command_failed"
        assert first["error_detail"].startswith("wait-for-device: timeout")
        assert len(records) == 1
        assert collect.needs_collection(first, retry_unresolved=False)


def test_truncated_screen_dumps_are_retryable_and_app_ids_are_checked(monkeypatch):
    phone = collect.Phone("adb", "serial")
    calls = []

    def fake_run(*arguments, timeout=12):
        calls.append(arguments)
        if arguments[:3] == ("shell", "uiautomator", "dump"):
            return f"dumped to {phone.dump_path}"
        if arguments[0] == "exec-out":
            return "<hierarchy><node"   # truncated XML
        return "Status: ok"

    monkeypatch.setattr(phone, "run", fake_run)
    with pytest.raises(collect.CollectionError) as caught:
        phone.tree()
    assert caught.value.status == "app_screen_unavailable"

    calls.clear()
    with pytest.raises(collect.CollectionError, match="invalid_content_id"):
        phone.open_work("1;reboot")
    assert calls == []
