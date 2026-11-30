#!/usr/bin/env python3
"""Python/Chrome core_title parity gate for the tracked extension source."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from normalizer import NORMALIZER_VERSION, analyze_name, extract_core_title  # noqa: E402


CASES = [
    "완벽한세계 1-200 완.txt",
    "19호실의 비밀 1-50화 완결.txt",
    "인생 2회차 아이돌의 럭키플랜 1-1099 완.txt",
    "죽는 연기의 제왕 1－243 완 ［현판, 고별］.txt",
    "톱스타 그 자체 외전 1-71 完 [서홍].txt",
    "Dr. 신선한 미래를 보는 의사 1-2부 483 외포 完",
    "헌터세계 재벌가주 1 325화 完.epub",
    "팽가신화@김도훈(북큐브) -379(완).txt",
    "東廠 完.txt",
    "검황 이계정벌하다 1 10 [완] - 한가.txt",
    "로판 l 시한부 악녀가 복수하는 방법.txt",
    "멸망한 세계의 전승자 총206화 완.epub",
    "무인도 표류일지 R 307(완).txt",
    "밀푸색마 1 100 완.txt",
    "서랍 속 청개구리完⓳ [디키탈리스].epub",
    "시장통 맛침명의 재벌처가 씹어먹다 256＋24 完.txt",
    "가끔씩 툭하고 러시아어로 부끄러워하는 옆자리의 아랴 양 04.5권.epub",
    "[[19금]] 떡타지의 주인공 친구가 되었다 0-631 완 [스투피르].txt",
    "구조 작품 {{R 307}}.epub",
    "[갱신 19禁완) 마조 수녀와 음마 신부 0-134 완 [ txt + epub ].txt",
    "신규 19禁완) 사랑을 먹고 자라는 마법소녀 0-83 완 [ txt + epub ]",
    "신작) 일러스트로 일인군단",
    "[재업로드] 마조 수녀와 음마 신부 0-134 완.txt",
    "나는 매달 치트키를 갱신할 수 있다 1-100 완.txt",
    "Lv2부터 치트였던 전직 용사 후보의 유유자적 이세계 라이프 01권.epub",
    "재벌은 1968부터 1-250 완.txt",
    "k200 장갑차.txt",
    "24／7 1권 [이내리].txt",
    "글밈 -2회차-드래곤은-유희를-즐긴다-1-201-완.txt",
    "어게인1997@삽자루(19N) -134(완).txt",
    "좀비묵시록 82-08 001-449 完.txt",
    "꾸롶 [밤오렌지] 백작과 하녀 2권완.epub",
    "CSS [백덕수] 데뷔 못 하면 죽는 병 걸림 1-644 完.epub",
    "판 [백덕수] 괴담에 떨어져도 출근을 해야 하는구나 1-371 1,2부 완결.epub",
    "CSS 완벽 가이드 1권.epub",
    "[19금] 튜토리얼로 회귀한 이유는 무엇일까(19N) 1-416 완",
    "[19금] 야설(근친) 작가로 살아남기 1-100 완.txt",
    # 충돌 회피 꼬리표는 확장자가 없어도 Python처럼 제거한다.
    "작품명_dup_2",
    "작품명 1-100_dup_3.pdf",
    # 잘못된 percent 시퀀스는 Python unquote처럼 U+FFFD로 바꾸고 나머지는 해독한다.
    "%E0%A4%A.txt",
    "100% %28완%29.txt",
    "a%2Fb 1-10.txt",
    # 외/外/에필로그 문구가 본편 범위·제목 판단을 바꾸지 않는다.
    "외계인 1-100 완.txt",
    "작품 1-100 外 1-3.txt",
    "작품 1-300 에필로그 포함.txt",
    # Span/unit/volume fields, not just the core title.
    "작품 1-300 에필로그 포함 외전 1-5.txt",
    "외계인 1 100 완 외전 1-5.txt",
    "작품 1%EA%B6%8C.txt",
    "1-100 外 1 10 완.txt",
    "Lv2부터 시작하는 작품 01권.epub",
    "작품 16.6부대 1-10.txt",
    "작품 2권합완.txt",
    "작품 1부완벽 1-20.txt",
    "작품 3권합의.epub",
    "작품 1부작용 1-30.txt",
    "작품명 04.5권 05권 (작가).epub",
    "[[5권]] 1권.epub",
]

READABLE_EXPECTATIONS = {
    "[19금] 튜토리얼로 회귀한 이유는 무엇일까(19N) 1-416 완": (
        "튜토리얼로 회귀한 이유는 무엇일까"
    ),
    "[19금] 야설(근친) 작가로 살아남기 1-100 완.txt": (
        "야설(근친) 작가로 살아남기"
    ),
}


script = """
import { NORMALIZER_VERSION, analyzeTitle, extractCoreTitle, extractReadableTitle } from './extension/normalizer.js';
let input = '';
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  const names = JSON.parse(input);
  console.log(JSON.stringify({
    version: NORMALIZER_VERSION,
    cores: names.map(name => extractCoreTitle(name)),
    readables: names.map(name => extractReadableTitle(name)),
    fields: names.map(name => { const a = analyzeTitle(name); return [a.effectiveMax, a.unit, a.startNumber, a.endNumber, a.volumeNumber, a.spanAmbiguous, a.complete, a.isSideStory]; }),
  }));
});
"""
result = subprocess.run(
    ["node", "--input-type=module", "-e", script],
    cwd=ROOT,
    input=json.dumps(CASES, ensure_ascii=False),
    text=True,
    capture_output=True,
    check=False,
)
if result.returncode:
    raise SystemExit(result.stderr or f"node failed: {result.returncode}")
payload = json.loads(result.stdout)
if payload["version"] != NORMALIZER_VERSION:
    raise SystemExit(
        f"normalizer version mismatch: python={NORMALIZER_VERSION} js={payload['version']}"
    )
mismatches = [
    (name, extract_core_title(name), js_core)
    for name, js_core in zip(CASES, payload["cores"])
    if extract_core_title(name) != js_core
]
if mismatches:
    for name, python_core, js_core in mismatches:
        print(f"MISMATCH {name!r}\n  python={python_core!r}\n  chrome={js_core!r}")
    raise SystemExit(1)
def python_fields(name):
    info = analyze_name(name)
    volume = info["volume_number"]
    return [info["effective_max"], info["unit"], info.get("start_number"),
            info.get("end_number"), list(volume) if volume is not None else None,
            bool(info["span_ambiguous"]), bool(info["complete"]), bool(info["is_side_story"])]


field_mismatches = [
    (name, python_fields(name), js_fields)
    for name, js_fields in zip(CASES, payload["fields"])
    if python_fields(name) != js_fields
]
if field_mismatches:
    for name, python_value, js_value in field_mismatches:
        print(f"FIELD MISMATCH {name!r}\n  python={python_value!r}\n  chrome={js_value!r}")
    raise SystemExit(1)
readable_mismatches = [
    (name, READABLE_EXPECTATIONS[name], js_readable)
    for name, js_readable in zip(CASES, payload["readables"])
    if name in READABLE_EXPECTATIONS and READABLE_EXPECTATIONS[name] != js_readable
]
if readable_mismatches:
    for name, expected, actual in readable_mismatches:
        print(f"READABLE MISMATCH {name!r}\n  expected={expected!r}\n  chrome={actual!r}")
    raise SystemExit(1)
print(f"normalizer parity ok: version={NORMALIZER_VERSION} cases={len(CASES)}")
