# 3단계 정기 sweep과 합본 절차 (1.6.0 설계)

> 상태: **부분 구현.** 버전 정립(1.6.0·`backend/policy_manifest.py`·normalizer 1.3.4)과 내용 지도 cache·보강(`backend/content_map.py`, 회귀 `public_tests/test_content_map.py`)이 구현됐다. `sweep`·`pair-packet`(`backend/stage3_sweep.py`, 회귀 `public_tests/test_stage3_sweep.py`)도 구현됐다. `file_pair` 판정·실행(`backend/stage3_cleanup.py`, 회귀 `public_tests/test_stage3_cleanup.py`)도 구현됐다. 합본(`backend/merge_candidates.py`, 회귀 `public_tests/test_merge_candidates.py`)과 watermark·`recall`도 구현됐다. 외부 리뷰(GPT Pro 20건, 네온 전수 리뷰)를 반영했고(회귀 `public_tests/test_stage3_neon_review.py`) 남은 것은 운영 사본 리허설과 실데이터 적용이다. 운영 주기는 [AI 직접 검토 운영](../operations/ai-review.md#운영-주기), 격리·판정 DB 관계는 [격리 정리 파이프라인](quarantine-review-pipeline.md), 합본의 원문 구간 규칙은 [중복 판정](../SPEC/duplicate-policy.md)과 [상보적 누락과 합본 후보](../operations/ai-review.md#상보적-누락과-합본-후보)가 기준이다. 진행은 [TODO](../TODO.md#보류된-설계와-계측)에서 관리한다.

## 목표

- `sweep`(3단계)과 `recall`(2단계 증분 회수)을 구현해 서재 전체 쌍의 관계를 한 번 정리하고, 그 결과를 다음 실행이 다시 읽지 않도록 정책 버전에 묶는다.
- 첫 실행은 **강화 sweep**이다(2026-12-01 확정). 부족한 데이터를 먼저 채워 전체 후보를 회수하고, 패치 이전 판정·관계를 재사용하지 않고 다시 판정한다.
- 상보적 누락(양쪽이 서로 없는 구간을 가진 같은 작품)의 합본을 일회성 감사 스크립트가 아니라 제품 명령으로 만든다.

## 단계 역할 변경 (2026-12-03 사용자 결정)

격리와 보류는 모두 2단계에서 AI가 본다. 3단계는 서재 전체에서 1단계가 놓친 중복 후보를 찾아 **보류로 강등**하고(열린 검토 관계), 판정과 처분은 2단계에 맡긴다.

2026-12-04 구현: `quarantine_review.py sweep-hold --report <sweep 출력>`(`backend/stage3_hold.py`, 회귀 `public_tests/test_stage3_cleanup.py`)이 처리할 것이 남은 쌍(`needs_ai`·`auto_one_copy`·`approved_pending`·`pending_followup`)마다 서재 파일끼리의 열린 관계(`sweep_candidate`)를 연다. 이전 판정은 관계 근거의 `prior_verdict`로 넘긴다. 파일은 옮기지 않고, 이미 열린 관계가 있거나 sweep 뒤 바뀌었거나 서재를 떠난 파일은 건너뛴다. 합본은 2단계 배치의 `merge` 항목으로 옮겼다(아래 5장의 명령을 그대로 쓰고 채택은 배치 승인으로 한다). `user_approved_discard` backfill 격리(결정 5)도 2단계 AI가 판정한다. 아래 4장의 `sweep-assess`·`sweep-apply` 흐름은 예전 경로로 남아 있으며, 분권 후보(`volume_cases`)는 아직 그 경로로만 처리한다.

## 처리 원칙 (2026-12-01 사용자 결정)

정리의 끝 상태는 **같은 작품은 서재에 한 벌**이다. 중복을 격리에 계속 두거나, 관계만 기록하고 house에 둘 다 남기는 것은 안전한 선택이 아니라 미해소다. 사람이 어느 쪽이 최신인지 헷갈리고 용량도 낭비된다. 손실 방지는 "버리는 쪽의 가치 있는 내용이 남는 쪽에 다 있음을 확인하고 버린다"는 뜻이다. 작가 인삿말·후기·공지·사이트 문구·오탈자처럼 가치 없는 차이만 있는 사본(예: 후기만 더 있는 이전본)은 합본·분권 없이 버린다. 판정 기준은 [AI 판정 지침](../operations/ai-review.md#판정-지침-가치-있는-내용과-버려도-되는-차이-2026-12-01)에 있다. AI 판단으로 사람 개입을 최소화하면서, 지울 사본을 찾고, 범위가 서로 다르면 합치거나 분권으로 정리한다.

같은 작품·겹치는 범위의 쌍은 다음 중 하나로 끝나야 한다.

| 끝 상태 | 실행 |
| --- | --- |
| 한 사본 유지 | `one_copy_ok` → 격리 → 2단계 영구 삭제 |
| 합본(빠진 회차 채우기) | 가장 온전한 판을 기준본으로, 빠진 회차만 다른 사본의 원문 구간에서 채움(예: 500화까지 있는 최신본에 없는 305화를 이전본에서) → `merge_needed` → 합본 입고 → 원본 격리 → 2단계 영구 삭제 |
| 분권 정리 | 서로 다른 권·범위는 같은 작품의 권으로 묶는다. 합본과 그 안의 단권은 한쪽으로 정리한다 |
| 둘 다 유지 | 정말 다른 작품, 또는 실질적으로 다른 판본(다른 결말·삽화판 등)만. 관계 기록 |

"한 벌"은 **같은 파일 형식 안에서**다(2026-12-01 사용자 결정). 확장자가 다르면(TXT·EPUB·PDF 등) 같은 책이어도 모두 남긴다. sweep은 이런 쌍을 `format_preserved`로 분류하고 판정·처분하지 않으며, 미해소로 세지 않는다.

네온 최종 리뷰(2026-12-01) 뒤의 상태:

- 분권 정리: sweep이 `--house`로 분권 후보(`volume_cases`)를 보여 주고, `sweep-assess`가 AI의 분권 묶음 계획(`volume_case_id`)을 받아 기존 분권 경로(`volume_review.apply_volume_plan`)로 실행한다(4장).
- 2단계 연속: sweep 승인으로 격리된 사본은 2단계에서 `approved_cleared`로 분류돼 다시 읽지 않고 영구 삭제된다. keep이 뒤에 다시 격리돼 계보가 이어진 항목은 승인 근거가 있으면 현재 keep으로 재검증한 뒤 삭제한다(`revalidate_purge`). 강화 3단계 직후 2단계를 한 번 실행해야 격리에 머물지 않는 것은 그대로다.
- 판본 유지 기준과 경계 사례: [AI 판정 지침](../operations/ai-review.md#경계-사례-2026-12-01-네온-리뷰-보완)에 명시했다.
- 보류 후속: 실행되지 않은 판정은 다음 sweep이 `approved_pending`으로 다시 읽지 않고 다음 batch에 넘기고, `merge_needed`·`foreign_insert`·`human_needed`는 `pending_followup`으로 남는다.
- 합본 원본의 버려도 되는 구간: 합류 검토의 `disposable_spans`로 지정한다(5장).
- 남은 것: 합본 안의 단권이 managed 판본·대표·보호면 `one_copy_ok`가 `discard_managed_member`로 막힌다(분권 경로에서 먼저 정리해야 함). `foreign_insert`의 혼입 구간이 관계의 다른 파일에 이미 있으면 합본 manifest의 `removals`로 잘라 낸다(5장). 서재 어디에도 없는 혼입 글은 2단계 배치의 `extract`가 원문 그대로 새 파일로 처리함에 써서 다음 실행이 입고한다. 판정 근거가 없는 계보 이동 격리는 `lineage_needs_verdict`로 막혀 AI 판정이 필요하다. 작품 관리(`work_management`)의 사람 보호는 sweep 차단 조건으로 따로 다루지 않는다.

## 1. 버전 정립

현재 버전이 흩어져 있어(서버 1.5.4, auditor 1.5.5, 쌍 정책 `1.5.5-copy-selection-v2`, normalizer 1.3.3, 정리 정책 `quarantine-cleanup-1.0`) batch가 어떤 기준으로 판정했는지 한 값으로 대조할 수 없다.

- 릴리스를 **1.6.0**으로 올린다(`library_server.SERVER_VERSION`).
- `backend/policy_manifest.py`가 판정에 영향을 주는 버전을 한 곳에 모은다: normalizer, fingerprint·fingerprint 정책, 쌍 정책·auditor, copy_selection, 본문 스케치, sweep 탐지 정책, AI 판정 정책. canonical JSON의 SHA가 **정책 묶음 ID**다.
- `review_batches.scope_json`과 `recall_watermarks.detection_policy_version`에 정책 묶음 ID를 남긴다. 탐지 정책이 바뀌면 watermark가 맞지 않아 full sweep이 필요하다는 신호가 된다.
- AI 판정 재사용 키는 기존대로 양쪽 raw SHA와 판정 정책 주 버전이다. 1.6.0 sweep의 판정 정책은 `sweep-1.0`, 2단계 정리에는 [현행 격리 정리 정책](../SPEC/state-and-index.md#상태-원본과-schema)을 사용한다.
- 감사 수정으로 좌표 규칙이 바뀌었으므로 normalizer를 **1.3.4**로 올린다. 운영 사본 대조에서 영향은 활성 파일 15건의 부·권 좌표뿐이고 다음 스캔이 다시 쓴다.

## 2. 데이터 보강 (강화 sweep의 선행 단계)

2026-12-01 운영 사본 기준으로 부족한 것:

| 부족분 | 규모 | 보강 |
| --- | --- | --- |
| 제목 독립 본문 스케치 | TXT 16,135개 중 82개만 보유, EPUB 0개 | 전체 TXT와 EPUB의 내용 지도를 계산해 저장(아래) |
| 현재 fingerprint 없는 활성 house 파일 | 139개 | 기존 감사 경로로 fingerprint 생성 |
| 미처분 격리의 기계 근거 없음 | 18건(`missing`) | `queue --compute`의 copy_selection 재계산을 sweep 근거로 사용(불변 근거 행은 그대로) |

### 내용 지도 (content map, 2026-12-01 결정, 외부 리뷰 반영 v2)

무거운 전체 읽기를 다시 하지 않도록, 한 번 읽을 때 본문 전체의 **내용 지도**와 다시 읽지 않고는 얻을 수 없는 위치·구조 정보를 함께 남긴다. 목표는 "서재 전체의 추출·정규화를 반복하지 않는 것"이다. 처분 직전의 현재 SHA·identity 확인과 경계 사례의 원문 읽기는 그대로 둔다.

- **청크 (`content-map-2`).** TXT는 기존 정규화(엄격 디코딩 → NFC → 공백 제거, fingerprint `normalized_sha256`과 같은 흐름), EPUB은 기존 spine 순서 visible text(`inspect_epub_spine_text`)를 쓴다. 문장 끝 문자 뒤 32자 창의 해시가 1/24 조건을 만족하는 곳에서 자른다(최소 128자, 최대 4,096자). 한 청크 길이 안에 문장 끝 경계가 없으면 **대체 경계**(코드 포인트 1/13 문자 뒤 창 해시 1/32)로 자르고, 그것도 없을 때만 4,096자에서 자른다. 그래서 문장 끝이 없는 본문도 앞부분 삽입 뒤에 경계가 다시 맞는다(리뷰 결함 7). TXT와 EPUB이 같은 규칙이라 형식이 달라도 같은 본문이면 같은 청크가 나온다. 매개변수 전체가 프로필 ID(`PROFILE_ID`)로 지도에 남는다.
- **원문 위치(TXT).** UTF-8·CP949는 줄바꿈 바이트가 다른 문자에 들어가지 않고 NFC가 줄바꿈을 넘어 결합하지 않으므로, 줄 단위로 엄격 디코딩·정규화해 fingerprint와 같은 정규화 흐름을 만들면서 정확한 위치를 함께 기록한다(정규화 SHA를 fingerprint와 대조해 어긋나면 실패). 저장: 정규화 4,096자마다의 anchor(정규화 위치·원문 바이트 위치·줄 번호), 회차 표지(`copy_selection._is_chapter`)의 같은 위치와 원문 앞 80자. UTF-16 파일은 기존 흐름으로 읽고 anchor를 남기지 않는다(`anchors_unsupported`).
- **손상 위치.** 엄격 디코딩이 실패하면 인코딩·줄·바이트 위치를 실패 기록에 남긴다.
- **EPUB 구조.** manifest(id·href·media type·zip CRC32·크기), spine 순서와 항목별 정규화 범위, package identifier, spine 본문 SHA. CRC32·크기는 압축 디렉터리에서 얻으므로 추가 해제가 없다.
- **저장 위치.** 상태 DB가 아니라 `.dedup_state/content_maps.sqlite3`의 **내용 주소 cache**(cache schema 2)에 둔다. 키는 raw SHA와 지도 버전이라 파일 이동·이름 변경과 무관하고, 상태 DB schema 변환이 필요 없다. 증거가 아니므로 지워도 다시 만들 수 있다(다시 읽는 비용만 든다).
  - `maps`: raw SHA, 지도 버전, 형식, 인코딩, 정규화 SHA·길이, 청크 수, 청크 목록(64비트 해시·길이 압축 blob)과 SHA, 프로필 ID, anchor(압축 blob), 특징 JSON(회차 표지, EPUB 구조, 인코딩 메모; 압축)
  - `postings(chunk_hash, map_id)`: 문서의 **모든 서로 다른 청크**를 담는 역색인(역색인 프로필 `all-distinct-chunks`, `INDEX_PROFILE_ID`). 표본 역색인은 긴 합본 안의 짧은 단권을 놓쳐(네온 리뷰) 쓰지 않는다. 역색인 프로필이 바뀌면 `content_map.py reindex`가 저장된 청크로 원문 읽기 없이 다시 만들고, 프로필이 맞지 않는 역색인으로는 회수를 거부한다
  - `failures`(사유·손상 위치), `runs`, `file_identities`(fingerprint가 없는 파일의 stat identity → raw SHA, 경로 없음)
- **후보 회수.** 문서 빈도(16 초과는 공통 문구로 제외)는 **현재 활성 서재의 지도에서만** 센다(cache에 남은 과거 사본이 현재 쌍을 가리지 않게, 리뷰 결함 11). 정규화 SHA가 같은 지도는 길이·형식과 상관없이 바로 짝짓는다(결함 10). 공유 청크는 3개, 단 작은 쪽이 게시한 청크가 그보다 적으면 그 전부다. 증분 회수는 새 지도들의 해시만 역조회한다(결함 19).
- **쓰임.** 후보 회수, 양방향 coverage와 순서, 상보적 누락, 합본 후보 위치, 오표제, 발췌 위치(anchor)를 다시 읽지 않고 계산한다. 이 값은 후보와 분류 근거다. 자동 처분의 동일성 증명은 기존 ordered-body 규칙(계획 단계에서 두 파일만 다시 읽음)과 raw·정규화 SHA 동일을 쓴다.
- **보강 실행.** 활성 house 파일마다 현재 지도 버전의 지도가 없으면 읽는다. 읽기 전후 identity가 같고, raw SHA(그리고 TXT는 정규화 SHA)가 fingerprint 기록과 같을 때만 저장한다. 상태 DB에는 쓰지 않는다. 병렬 실행은 작업자 수의 2배까지만 동시에 맡기고, 끝난 지도는 바로 저장·해제한다. 읽기 예산에 닿으면 새 작업만 멈추고 이미 읽고 있던 결과는 저장한다(결함 8). 2026-12-01 실제 표본 75개(약 290MB): 단일 프로세스 14.6초(약 20MB/s), 실패 0건, 정규화 SHA 전부 일치, cache 2.3MB. 전체(약 88GB)는 8프로세스로 15분 안팎, cache 약 0.7~0.9GB로 추정한다.
- **auditor 연결.** 1단계 auditor는 cache가 있으면 지도에서 제목 독립 후보를 얻고(`global_content_signatures` 이유), `--content-recall-sweep`은 지도가 있는 파일을 다시 읽지 않는다(결함 12).
- **명령.** `content_map.py backfill [--workers N] [--limit N] [--paths-file F] [--max-read-bytes N] [--retry-failed]`, `content_map.py coverage`(파일을 읽지 않는 적용 범위 보고, cache가 없으면 만들지 않음), `content_map.py reindex`. 상태 DB는 `mode=ro`로 한 번 읽는다. 동시 실행은 cache 옆 lock 파일로 막는다. 보고·sweep·auditor는 cache를 읽기 전용으로 연다. 쓰기로 여는 명령(`backfill`·`reindex`)은 `maps(raw_sha256, map_version, profile)` covering index를 만든다. 큰 BLOB 뒤의 `profile` 열을 행에서 읽지 않으려는 것이다(2026-12-04, 2만 개 조회 5초대→즉시).
- **네온 리뷰 보완(2026-12-01).** 보강 대상은 fingerprint 상태와 관계없이 모든 활성 파일이고(`raw_only`·`decode_lossy` 포함, 경로가 여럿이면 모두 시도), 읽지 못한 파일은 `unmappable`로 세어 쌍을 AI로 넘긴다. CR만 쓰는 줄바꿈도 줄로 나눈다. EPUB 지도는 package 메타데이터(제목·작가·언어 등), spine 항목별 제목·참조 자산과 없는 참조(`missing_assets`, `missing_asset_count`)를 함께 저장한다. 지도는 `CONTENT_PROFILE_ID`(청크·추출·회차 표지 규칙)가 맞을 때만 쓴다. 순서 비교는 반복 청크마다 최대 8곳을 보는 가장 무거운 순서 사슬이라, 앞부분의 반복 서장이 본문 일치를 가리지 않는다. auditor는 자기 상태 DB 옆의 cache만 읽고 cache가 손상돼도 회수 없이 계속한다.
- **운영 사본 리허설 보완(2026-12-01).** 가볍게 손상된 TXT(`lossless_legacy_text`, 인코딩 `lossless:<codec>`)는 fingerprint와 같은 방식(풀 수 없는 바이트를 escape로 보존)으로 읽고, 청크에서는 손상 바이트를 U+FFFD로 바꾸며 정규화 위치를 `damage`(개수, 앞 200곳)에 남긴다. fingerprint 대조는 기존 lossless digest로 한다. fingerprint 없는 파일도 엄격 판별이 실패하면 같은 방식을 시도한다. 손상 본문이 걸린 쌍(raw가 다를 때)은 자동 처분하지 않고 `damaged_text`로 AI에 넘긴다. EPUB 지도는 관대한 읽기(`inspect_epub_spine_text(tolerant=True)`)로 없는 spine 문서·manifest id 중복·문서가 아닌 spine 항목, 압축 파일 안에서 끝나는 `..` 경로(바깥으로 나가는 경로는 건너뜀)를 처리하고 `problems`·`problem_count`에 남긴다. 중복 증명용 읽기는 계속 엄격하다. UTF-16 손상 파일의 끝 홀수 바이트(U+DC00~U+DCFF)도 손상으로 센다. 지도 하나를 저장하지 못하면 그 파일만 `store_error`로 기록하고 실행을 계속한다.
- **전체 보강 결과(2026-12-01, 운영 경로).** 대상 20,008개 중 20,000개 지도(TXT 16,436 · EPUB 3,564), 읽기 불가 8개(`decode_lossy`, AI로 이관). 6작업자로 약 40분(약 27MB/s, 서비스 실행 중), cache 2.06GB(역색인 약 4,070만 행; 표본 역색인 기준 추정 0.7~0.9GB보다 큼). 첫 실행은 손상 TXT 회차 제목의 escape 문자 저장 오류로 약 5,000개에서 멈췄고, 수정 뒤 이어서 실행했다.

#### 저장하지 않기로 한 것 (2026-12-01)

- **줄 단위 digest.** ordered-body 증명을 지도만으로 하려면 줄마다 해시·길이가 필요하다(평균 줄 50~100자 가정 시 6.7~13GB). 자동 처분 증명은 계획 단계에서 해당 두 파일만 다시 읽으면 되므로 저장하지 않는다. 줄 해시만으로는 기존 문자 단위 보정(refinement)도 재현할 수 없다.
- **정규화 본문 사본.** 임의의 미래 청크 규칙을 재읽기 없이 지원하려면 정규화 본문 전체(약 187억 자)를 따로 저장해야 한다. 청크 규칙을 바꾸는 일은 드물고 그때는 다시 읽는다.
- 이 둘이 필요해지면 새 지도 버전과 함께 다시 결정한다.

#### 버전 경계

| 바뀐 것 | 다시 하는 일 |
| --- | --- |
| 지도 프로필(청크·추출·정규화) | 해당 원문을 다시 읽는다(`MAP_VERSION`) |
| 역색인 정책(`INDEX_PROFILE_ID`, DF·최소 공유 수) | `content_map.py reindex`로 저장된 청크에서 역색인만 다시 만든다(원문 읽기 없음) |
| 탐지 정책(`detection_policy_id`) | 후보 전체 재검토(full sweep). 원문 읽기와는 별개 |
| 판정 의미(판정 정책 주 버전) | 판정 재사용 중단, 다시 판정 |
| 실행 조건(보호·대표·사람 관계) | 실행 직전·관리형 lock 안에서 다시 확인 |

## 3. `sweep` (읽기 전용 후보·분류)

`quarantine_review.py sweep`. 출력은 `periodic_sweep` batch의 inventory이며 DB를 바꾸지 않는다.

- **후보 회수**(합집합, 쌍마다 출처를 남김):
  1. 기존 auditor의 제목·core·좌표·alias 후보(서재 전체)
  2. 내용 지도 역색인의 제목 독립 후보(TXT·EPUB 전체, 모든 청크)
  3. 단독 파일의 오표제 후보(지도는 다른 core와 맞고 제목 후보가 없는 파일)
  4. AI 판정이 없는 `user_approved_discard` 폴더 근거 `cleared` 격리 23건(`quarantine_op`, 결정 사항 5)
  5. 강화: 패치 이전 decision 46건과 legacy 판정 383행이 걸린 쌍(재사용하지 않고 다시 판정)
- **제외**: 1.6.0 이후의 유효한 `file_pair` 판정(양쪽 SHA·판정 정책 주 버전 일치), 패치 이후 사람 decision이 걸린 쌍(결정 사항 6). 보호·대표·판본은 제외 조건이 아니라 실행 조건이다.
- **기계 분류**: 먼저 내용 지도로 양방향 coverage·순서·상보적 누락을 계산하고, 자동 처분 후보만 양방향 copy_selection과 EPUB reading-payload 비교(파일 재읽기)로 확정한다.
  - `auto_one_copy`: raw 동일, 정규화 동일, 양방향 95% 이상이고 copy_selection이 `policy_default`·`prefer_copy`이며 좌표·형식·보호 충돌이 없음
  - `needs_ai`: 그 밖의 쌍과 사유(단방향, 상보적 누락 의심, 형식 차이, 관계 충돌, 오표제)
  - `blocked`: 읽기 실패·identity 변경
- 쌍이 같은 파일을 공유하면 연결 성분으로 묶어 AI가 성분 단위로 본다. 성분 안의 모든 쌍에 사람 보존 판정 veto를 적용한다(house 정리의 `groups_compatible`과 같은 규칙).
- `pair-packet --left A --right B`는 지도의 양방향 gap(정규화 좌표)을 원문 줄로 역매핑해 발췌한다(앞뒤 문맥·직전 회차 제목, 문자 상한). 읽기 직전 양쪽 raw SHA를 fingerprint와 대조한다. TXT 쌍만 발췌하고 EPUB은 `ai_review_tools.py`로 넘긴다.

#### 구현된 분류 세부 (stage3-sweep-1)

- 대상은 활성 house의 TXT·EPUB이다. 제목 후보는 `file_analysis.core_title`(NFC·casefold)이 같은 파일 묶음이며, 64개를 넘는 묶음은 건너뛰고 `title_group_overflow`로 센다. raw 동일한 활성 사본은 지도 하나를 공유하므로 `content` 출처로 직접 짝짓는다.
- 분류 순서: 지도 없음 → `blocked`(`map_missing:left|right`) / 패치 이후 사람 decision → `human_decided` / 같은 쌍의 비-legacy `file_pair` 판정이 양쪽 raw SHA와 판정 정책 주 버전까지 같음 → `assessed`(다르면 `assessment_stale` 사유) / 양방향 coverage 5% 미만 → `no_relation` / 형식이 다름 → `format_preserved` / 같은 본문(정규화 동일 또는 양방향 95% 이상)이고, 계획 단계에서 증명할 수 있으며(정규화 동일이거나 양쪽 정규화 10만 자 이상), 이전 sweep의 자동 증명 실패 목록에 없고, 보호 사유·상보적 누락이 없는 TXT → `auto_one_copy` / 그 밖 → `needs_ai`.
- `needs_ai` 사유: 보호 사유(`protected`·`representative`·`variant_mismatch`·`managed_variant`·`coordinate_conflict`·`legacy_relation`), 관계(`complementary`·`same_body`·`containment`·`partial_overlap`), 증명(`short_body`: 같은 본문이지만 ordered-body 증명 최소 길이 미만, `auto_proof_failed`: 같은 바이트의 자동 증명이 이전 계획에서 실패), 형식(`epub`), 출처(`legacy_rejudge`·`title_independent`).
- `auto_one_copy`와 `needs_ai` 쌍은 파일을 공유하면 같은 `component`로 묶는다. 실행 계획은 성분 안의 모든 쌍에 사람 판정 veto를 다시 적용한다.
- 네온 리뷰 보완(2026-12-01):
  - 제목 후보는 `core_title`뿐 아니라 같은 managed work와 work alias로도 묶는다. 64개를 넘는 묶음(긴 시리즈)은 좌표가 맞는 파일(같은 권·겹치는 범위)끼리만 짝짓고, 그래도 묶음당 5,000쌍을 넘을 때만 `title_group_overflow`다.
  - 지도가 없는 쪽이 읽을 수 없는 파일(`unmappable`)이면 `blocked`가 아니라 `needs_ai`(`unmappable:left|right`)다.
  - 자동 처분은 읽을 이유가 없는 쌍에만: 제목으로 회수된 쌍이고, legacy 판정·관계가 없고, 결정 대기 파일이 아니며, 어느 쪽에도 2,000자 이상 상대에 없는 구간이 없어야 한다. 그렇지 않으면 `needs_ai`(`unique_passage`·`title_independent`·`awaiting_decision`).
  - 같은 바이트에 실행되지 않은 판정이 있으면 `approved_pending`(다시 읽지 않고 다음 batch로 넘김), 후속 절차가 필요한 판정(`merge_needed`·`foreign_insert`·`human_needed`)은 `pending_followup`이다.
  - `pair-packet`은 UTF-16 등 fingerprint 인코딩으로 읽는다.
- inventory는 `auto_one_copy`·`needs_ai` 쌍(양쪽 file ID·raw SHA·분류)과 3단계로 미룬 격리 operation의 2단계 inventory이며, 그 SHA가 `inventory_sha256`이다. 출력에 정책 묶음(`policy`)과 적용 범위(`coverage`: 활성·지도 있음·없음, 회수 통계)를 남긴다.
- 2026-12-01 운영 사본(지도 75개 표본 cache) 실행: 활성 대상 20,008개, 제목 후보 16,263쌍(대부분 같은 작품의 다른 권), 묶음 초과 1개, 3단계로 미룬 격리 25건, 지도가 없어 전부 `blocked`. 약 3초. 전체 지도 보강 전에는 분류 수치가 의미 없다.

## 4. 판정 기록과 실행 (`assess`·`plan`·`apply`의 `file_pair` 확장)

- `assess`는 `subject_kind=file_pair` 판정을 받는다. 입력은 sweep inventory SHA와 양쪽 현재 raw SHA. 판정 종류는 기존 8개를 그대로 쓴다.
- 판정에서 실행으로:

| 판정 | 실행 (batch 수량·plan SHA 1회 승인) |
| --- | --- |
| `one_copy_ok` | 선호하지 않는 쪽을 관리형 `user_quarantine`(keep = 선호 사본)으로 격리. item은 판정이 연결된 `cleared`로 생기고 영구 삭제는 다음 2단계에서 한다 |
| `both_preserve_variant` | `same_work_distinct_variant` 관계 저장(`actor=user_approval`) |
| `distinct_work` | `distinct_work` 관계 저장 |
| `merge_needed` | 5장의 합본 절차 |
| `foreign_insert` | 혼입 구간 분리 보류 목록(원문 그대로 분리, 별도 입고) |
| `keep_direction_wrong` | file_pair에서는 쓰지 않는다(`one_copy_ok`의 선호 사본으로 표현) |
| `technical_unresolved`·`human_needed` | 사람 검토 목록. 처분하지 않음 |

- 패치 이전 관계를 뒤집는 판정은 `apply_decision`의 supersede로 같은 batch 승인에 포함한다(결정 사항 6).
- 격리 대상이 보호·대표·managed 판본이면 기존 관리형 미리보기가 거부하므로 계획 단계에서 `preview:` 사유로 차단한다.

#### 구현된 판정·실행 세부 (stage3-cleanup-1)

명령은 `quarantine_review.py sweep-assess`·`sweep-plan`·`sweep-apply`다.

- **`sweep-assess --batch FILE`** (DB만): 입력은 `{"kind": "sweep_assessments", "inventory_sha256", "assessments": [...]}`. 쌍 판정은 `left_file_id`·`right_file_id`·양쪽 `*_raw_sha256`·`verdict`·`reason`·`preferred_file_id`(`one_copy_ok`는 필수)·`read_ranges`·선택 `evidence_path`/`evidence_sha256`이고, `human_needed`는 `question`과 두 개 이상의 `options`가 필수다. 분권 묶음 계획은 `volume_case_id`·`source_revision`·선택 `selected_file_ids`·`target_folder_name`·허용 플래그·`reason`이다. 이전 batch의 실행되지 않은 판정은 다시 받지 않고 이어받는다(`carried_assessments`). 그 밖에 3단계로 미룬 격리 판정은 2단계 형식(`operation_id`…)이다. root lock 아래에서 sweep을 다시 계산해 inventory SHA가 같아야 하고, 쌍은 `needs_ai`·`auto_one_copy`여야 한다. 하나라도 어긋나면 batch 전체를 거부한다. 통과하면 DB backup 1회 뒤 `periodic_sweep` batch(범위에 정책 묶음 ID·탐지 ID·sweep 수·판정받지 않은 `auto_one_copy` 쌍 목록)와 판정을 한 transaction에 쓴다. 쌍 판정의 정책은 `sweep-1.0`, 격리 판정에는 2단계 정리 정책을 기록한다.
- **`sweep-plan --batch ID`** (읽기 전용): 판정 쌍과 batch의 자동 쌍마다 양쪽 파일이 활성 house이고 fingerprint·실제 바이트·identity가 판정 때와 같은지 다시 해시한다. 패치 이후 사람 decision이 생긴 쌍은 막는다.
  - 자동 쌍은 raw SHA 또는 fingerprint 정규화 SHA가 같으면(다시 해시한 현재 바이트) 길이와 상관없이 동일로 증명한다. 그 밖에는 TXT ordered-body 규칙(양방향 95%·copy_selection `policy_default`·`prefer_copy`)을 파일로 다시 증명한다. keep은 copy_selection의 선호 쪽, 없으면 기존 house 보관본 선택 규칙이다. 증명이 안 되면 `ordered_body_proof_failed`로 막고, 실행 결과의 `auto_proof_failed`에 남겨 다음 sweep이 그 쌍을 AI 대상으로 돌린다. EPUB 쌍은 자동으로 다루지 않는다.
  - 버릴 쪽이 보호·대표·managed 판본이면 막는다(`discard_protected`·`discard_managed_member`).
  - 쌍 사이 규칙: 한 파일은 한 번만 격리(`discard_twice`), 다른 항목이 격리하는 파일을 keep으로 쓰지 않음(`keep_discarded_in_plan`), 같은 keep으로 모이는 파일들 사이에 패치 이후 사람 관계가 있으면 그 keep의 격리 전부(`human_veto_in_group`), 격리되는 파일의 관계 기록(`file_discarded_in_plan`).
  - 관리형 미리보기(`quarantine_preview`·`relationship_preview`)의 SHA를 항목에 고정한다. 같은 관계가 이미 있으면 `already`, 대표를 바꾸는 격리는 막는다.
  - **keep 사슬 수렴**: A<B<C처럼 keep이 이어지면 A와 B 모두 최상위 keep C로 격리한다. 같은 사본을 두고 자동 쌍과 AI 판정이 다르면 AI 판정이 이긴다(`merged_duplicates`의 `superseded_by_ai`).
  - 다른 미처분 격리의 keep인 파일은 격리하지 않는다(`keep_of_unresolved_quarantine`).
  - 자동 증명은 `discard_unique_material`이나 선호 역할이 `discard`인 쪽을 keep으로 쓰지 않는다.
  - 패치 이전 사람 관계가 걸린 쌍에 `one_copy_ok`가 나오면 그 관계를 먼저 취소(`cancel_decisions`)하고 격리한다.
  - 분권 묶음 계획(`volume`)은 기존 분권 미리보기로 검증하고 미리보기 SHA를 고정한다.
  - 3단계로 미룬 격리 판정은 같은 batch의 2단계 계획(`operations`)으로 넣는다. 그 계획이 keep으로 쓰는 파일을 바깥 격리가 없애지 않는다(`keep_of_planned_operation`). 관계 교정은 실제 실행기(`correct_decision`)가 받아들일 고립 쌍일 때만 계획한다(`preview:correction_not_isolated`). 실행 SHA는 batch ID, 격리·관계 목록, 2단계 계획의 batch·kind와 **실행 목록 내용 자체의 SHA**를 함께 고정한다(안에 적힌 SHA 문자열은 쓰지 않는다).
- **`sweep-apply --plan FILE --confirm-count N --confirm-plan-sha256 SHA`**: 2단계 계획이 같은 batch인지, 파일 내용의 SHA·실제 목록에서 다시 센 수·확인 값·현재 계획 SHA가 모두 같은지 확인해야 시작한다. 2단계 계획 → 관계 취소 → 관계 → 쌍 격리 → 분권 묶음 순서로 기존 관리형 경로에 위임한다. 관계와 격리는 200개씩 묶어 묶음마다 lock 한 번, Doctor 한 번, DB backup 한 번, actual run 하나로 실행한다(`apply_relationships`·`apply_quarantines`). 관계·격리 단계는 관리형 root lock 안에서, 바꾸기 직전에 sweep 규칙을 다시 확인한다(그 쌍의 패치 이후 사람 관계, 격리할 사본의 SHA·보호·대표·판본, 같은 keep으로 모이는 사본들 사이의 사람 관계).
  - 관계는 `apply_relationship`이 `actor=user_approval`·batch·판정 ID를 결정과 **같은 transaction**에 기록한다(새 관계와 교정 모두). 사람 판정이 아니므로 다음 sweep이 다시 판단할 수 있고, 같은 바이트의 판정은 재사용된다.
  - 격리는 `apply_quarantine`이 `trash_bin/sweep_one_copy`로 옮긴다. item은 같은 commit에서 `cleared`(`user_approval:sweep:<batch>:<근거>`)로 생기고, 영구 삭제는 다음 2단계 정리(`plan --include-cleared`)가 맡는다. index는 격리마다가 아니라 끝에 한 번 갱신한다.
  - 중간 실패는 그 지점에서 멈추고 batch를 열어 둔다(`failed`). 실행이 끝난 뒤 사후 확인(최종 Doctor, index 갱신, 관리형 단계의 `needs_review`)이 실패하면 상태는 `needs_review`이고 문제 목록을 남긴다. 실행이 끝나면 batch를 닫는다.

## 5. 합본 절차 (`merge`)

2026-11-16 감사의 일회성 스크립트(후보 생성·검증·입고)를 `backend/merge_candidates.py`와 `quarantine_review.py merge-*` 명령으로 옮긴다. TXT만 지원하고 EPUB 합본은 보류(사람 검토)한다.

1. **구간 선택(AI)**: `packet`의 차이 구간을 읽고 기준본과 삽입 구간을 고른다. 입력은 원본 file ID·현재 raw SHA·인코딩, 원문 half-open 문자 좌표, 앞뒤 anchor, 선택 이유다. 연결 문장 생성·의역·요약은 받지 않는다.
2. **후보 생성(결정적)**: `merge-build`가 manifest만으로 후보 바이트를 만든다. 공백·줄바꿈도 원문 구간에서 가져온다.
3. **검증(결정적)**: 기준본이 정확히 재구성되는지, 삽입 구간마다 원본 바이트와 같은지, 기준본의 종결부가 그대로인지, 중복 삽입이 없는지 확인한다. 각 원본의 본문 전체가 합본에 순서대로 포함되는지 coverage를 계산한다. 반복·재배치로 설명되는 차이는 후보로 만들지 않는다.
4. **AI 합류 검토**: 회차 경계·중간과 마지막 회차·외전·작품 경계를 읽고 `merge_needed` 판정(후보 SHA 포함)을 `assess`로 기록한다.
5. **반영(관리형)**: 후보를 root lock·backup·actual-run manifest 아래 `house_ingest`로 기준본 폴더에 `[복구합본]` 이름으로 입고한다. coverage가 증명된 원본은 **둘 다** 합본을 keep으로 `user_quarantine`한다(2026-12-01 기본값). 증명되지 않은 원본과 보호·대표·managed 판본은 남기고 사유를 기록한다.
6. **완료 검증**: house의 합본을 manifest로 다시 구성해 바이트·SHA를 대조하고 Doctor·미완료 작업·index를 확인한다.

#### 구현된 합본 세부 (merge-candidates-1)

**현재 계약(2026-12-04, `merge-candidates-5`).** 아래 버전 항목은 이 계약이 쌓인 기록이고, 앞의 1~6과 버전 항목의 옛 표현(엄격 디코딩, 모든 줄이 같은 순서로 포함, 보호·대표 원본은 남김)보다 이 요약이 앞선다.

- **원본**: 활성 house TXT, 2단계가 합본을 위해 보류한 격리 사본(`hold_merge`), 열린 관계의 입고 대기 사본. 엄격 디코딩되지 않는 원본은 대체 문자가 가장 적은 인코딩(`<인코딩>+replace`)으로 읽는다. 대체된 줄이 다른 인코딩으로 엄격하게 읽혀 대부분 한글이면 그 원본은 격리·영구 삭제하지 않는다(`recoverable_damaged_text`).
- **후보**: 기준본을 그대로 두고 다른 사본의 원문 줄 구간을 줄 경계에 넣는다. 관계의 다른 파일이 가진 혼입 블록은 잘라낼 수 있다(`removals`).
- **처분 허용(포함 증명)**: 원본의 정규화 줄이 순서 사슬로 합본에 있거나, 교정(같은 구간의 80% 유사 줄 또는 500자 미만 빈칸, 합계 원본의 15% 이하), 반복 줄의 구간별 개수 대조, 합류 검토가 지정한 버려도 되는 구간(원본의 10% 이하, `duplicate`는 합본에 원본만큼 있을 때만), 보유 파일이 증명한 잘라낸 구간으로 설명돼 누락이 0이어야 한다(`covered`). 정확한 포함이 아니라 이 예외를 적용한 증명이다. 영구 삭제 때 같은 증명을 채택 증거(`merge_proofs/`)로 다시 한다.
- **보호와 판정**: 보호·대표·판본 멤버 원본은 대표를 합본에 넘길 수 있을 때만 격리된다(`handover`·`sole_member`). 원본(또는 판본) 사이에 사람의 판정(패치 이후, 또는 언제든 복원 흐름의 `local_user`)이 있으면 막고, 그 밖의 둘 다 유지 판정은 `supersedes`로 이름 대야 한다(배치·단독 `merge-plan --supersedes` 같음).
- **승인**: 계획 SHA는 manifest·후보·build 보고·합류 검토의 SHA, 목적지, 판정 ID, `supersedes`, 처분·남김 목록을 묶는다. `approval_identity`는 그중 진행 상태(입고 여부·끝난 격리)를 뺀 승인 내용이고, 배치 승인과 재개가 이것으로 같은 승인인지 본다.

명령은 `quarantine_review.py merge-build`·`merge-plan`·`merge-apply`다. 2026-11-16 감사와 같은 **기준본 보존·삽입** 모델이다: 기준본 전체를 그대로 두고, 기준본의 줄 경계에 다른 사본의 원문 줄 구간을 끼워 넣는다.

- **manifest**: `{"kind": "merge_manifest", "base": {file_id, raw_sha256}, "insertions": [{"insert_at", "anchor_before"?, "donor": {file_id, raw_sha256}, "spans": [[start, end], ...], "reason"}]}`. 좌표는 엄격 디코딩한 원문(줄바꿈 원형 유지)의 문자 위치다. 삽입 위치는 오름차순이고 서로 달라야 한다.
- **`merge-build --manifest M --output-dir D`**(상태 DB 읽기 전용, 0700 비공개 디렉터리에 새 파일 2개): 모든 원본이 활성 house TXT이고 fingerprint·실제 바이트·identity가 manifest SHA와 같은지 확인한다. 거부 조건: 삽입 위치가 기준본 줄 경계가 아님, anchor 불일치, 다른 사본 구간이 줄 단위가 아님·BOM 포함·같은 구간 재사용, 삽입이 정규화 500자 미만, 삽입의 100자 탐침 절반 이상이 이미 기준본에 있음(반복 삽입). 후보는 UTF-8로 쓴다. 기준본 재구성(삽입 제거 후 원문과 동일)을 확인하고, 원본마다 **정확한 포함**(원본의 비어 있지 않은 정규화 줄 전부가 후보에 같은 순서로 있음; 하나라도 빠지면 `covered=false`, 빠진 줄 수·문자 수 보고)과 판정 문제를 보고한다. 삽입은 기준본뿐 아니라 앞선 삽입과도 탐침을 비교해, 두 사본의 같은 구간을 두 번 넣는 것을 거부한다. 기준본 뒤 추가는 기준본이 줄바꿈으로 끝날 때만, 기준본 중간 삽입은 삽입 끝이 줄바꿈일 때만 받는다(EOF 접합). 보고에 목적지(기준본 폴더의 `<이름> [복구합본].txt`)와 원본별 인코딩·BOM을 고정한다.
- **AI 합류 검토**: 삽입 경계의 앞뒤 회차·중간과 마지막 회차·작품 경계를 읽고 `{"kind": "merge_join_review", "candidate_sha256", "accepted": true, "reason", "read_ranges", "disposable_spans"?}`를 쓴다. `disposable_spans`는 원본의 버려도 되는 줄 범위(`file_id`·`raw_sha256`·1부터 세는 `lines: [처음, 끝]`·`kind`(`afterword`·`greeting`·`notice`·`ad`·`site_text`·`toc`·`duplicate`)·`reason`)이고 원본 크기의 10%까지다. 지정 줄은 포함 판정에서 빠지고 `waived_chars`로 보고된다.
- **v2 보완(네온 리뷰, `merge-candidates-2`)**: 포함 판정은 줄 단위의 가장 무거운 순서 사슬이라, 뒤쪽의 흔한 줄(구분선)이 나머지 본문을 가리지 않는다. 범위가 겹쳐 이어지는 사본(1~300화 + 200~500화)은 기준본 끝에 줄바꿈이 없으면 마지막 삽입에 `join_newline`을 지정해 줄바꿈 하나를 넣는다(그 밖의 위치·이미 줄바꿈으로 끝나는 기준본에는 거부). 2단계가 합본을 위해 보류한 격리 사본(`hold_merge`)도 원본으로 쓸 수 있고, 합본이 반영되면 그 격리 item을 합본 keep으로 옮긴다. 원본 사이에 패치 이후 사람 관계가 있거나(`human_relation_between_sources`) 원본이 다른 미처분 격리의 keep이면 막는다.
- **v3 교정 수준 차이(`merge-candidates-3`, 2026-12-04 사용자 결정)**: 포함 판정은 원본의 각 빈칸(순서 사슬이 맞추지 못한 연속 줄)을 교정으로 볼 수 있다. 빈칸 줄 중 같은 앞뒤 기준 줄 사이의 합본 줄과 80% 이상 같은 줄은 교정이다. 나머지가 정규화 500자 미만인 빈칸은 흩어진 작은 차이로 보고 통째로 교정이다. 교정은 `revision_chars`로 보고하고 누락이 아니다. 원본의 15%를 넘으면 교정이 아니라 개작으로 보고(`too_much_revision`) 원본을 남긴다. 합본에 9번 넘게 나오는 줄(구분선·짧은 감탄)은 순서 사슬에서 빼고 개수로 대조한다(`frequent_chars`). 이전 사슬은 같은 줄을 8곳까지만 후보로 봐서 기준본조차 자기 자신을 포함하지 못한다고 판정했다. `merge-suggest --base <file_id> --donor <file_id> [--output]`(읽기 전용)은 두 사본의 줄 diff로 manifest를 만든다. 다른 사본에만 있는 연속 줄이 정규화 500자 이상이고 기준본에 대부분 없으면, diff가 놓는 기준본 줄 경계에 삽입한다. 같은 자리에 기준본 자신의 줄이 있으면, 다른 사본 줄의 대부분이 그 교정일 때 넣지 않고, 아니면 기준본 줄 뒤에 넣는다(가장자리의 교정 줄은 뺀다). 결과의 `suggestion`에 넣은 문자 수, 건너뛴 덩어리 수, 예상 포함 판정이 있다. 넣을 덩어리가 없으면 거부한다(그 쌍은 한 사본 정리 대상이다). manifest를 고치거나 그대로 `merge-build`에 넘긴다. 채택의 사전·사후 Doctor는 문제가 모두 우리 소유 일반 파일의 `unsafe_file_link`이면 링크가 하나가 될 때까지(최대 60초, 스캔과 같은 대기) 기다린 뒤 전체 Doctor를 다시 돌린다. 동기화 서비스가 방금 게시한 파일에 잠깐 두 번째 링크를 두면 한 배치의 두 번째 합본이 멈췄기 때문이다. 다시 돌린 Doctor가 깨끗해야 진행한다.
- **v5 반복 줄은 구간 안에서 대조(`merge-candidates-5`, 2026-12-04 GPT Pro 리뷰 C2·C4)**: 개수로 대조하는 반복 줄은 합본에 9번 넘게 나오고 정규화 80자 이하인 줄이다(긴 줄은 순서 사슬에 남는다). 원본 전체가 아니라 같은 앞뒤 기준 줄 사이의 합본 구간에서 개수로 맞춘다. 그 구간에 남은 사본이 없는 반복 줄은 그 구간의 빈칸에 합쳐 같은 교정 규칙(80% 유사·500자)으로 본다. v4는 모자란 반복 줄을 원본 전체에서 따로 세어 500자 미만이면 교정으로 봤다. 그래서 반복 줄(공백 줄 등)이 빠진 구간을 500자 미만 조각으로 나누면 구간 전체가 교정으로 통과했고, 운영에서 작가 후기·독자 Q&A 약 1만 자가 이렇게 통과했다. 합류 검토의 `duplicate` 구간은 합본에 그 줄이 원본만큼 있을 때만 면제한다(다른 종류는 지정대로 면제).
- **깨진 원본과 BOM(같은 `merge-candidates-4`)**: 어느 인코딩으로도 엄격 디코딩되지 않는 원본은 깨진 글자(U+FFFD)가 가장 적은 인코딩으로 읽고, build 보고의 원본 인코딩을 `<인코딩>+replace`로 기록한다. 이후 읽기는 기록대로 디코딩하므로 오프셋과 재구성이 결정적이다. 보고는 원본별 `replacement_chars`와 `candidate_replacement_chars`를 내고, 합본 계획의 `replacement_chars`가 승인 계획에 실린다. 파일 첫머리 BOM 바로 뒤도 줄 시작으로 보며, `merge-suggest`는 BOM이 있는 파일의 첫 덩어리를 BOM 뒤에서 잘라 넣거나 BOM 뒤에 넣는다(줄 diff는 첫 줄의 BOM을 무시한다). 버려도 되는 구간의 줄은 반복 줄 개수 대조보다 먼저 빠진다(구분선이 많은 구간을 지정해도 개수 부족으로 남지 않는다).
- **혼입 블록 잘라내기(`removals`, 같은 `merge-candidates-4`)**: manifest에 `"removals": [{"start", "end", "held_by": {file_id, raw_sha256}, "reason"}]`를 줄 수 있고, 이때 `insertions`는 비어도 된다. 잘라낼 구간은 기준본의 줄 단위·정규화 500자 이상이고, 오름차순으로 겹치지 않으며, BOM을 포함하거나 삽입을 안에 품지 않는다. `held_by`는 원본이 아닌 다른 활성 house 파일(관계의 다른 쪽)이고, build는 잘라낸 글 전부가 그 파일에 같은 순서로 있음(교정 15% 이내)을 포함 판정으로 증명해 `held_coverage`로 보고한다. 기준본 재구성은 잘라낸 구간을 되돌려 확인하고, 기준본 포함 판정은 잘라낸 줄을 `held_chars`로 뺀다. 계획은 보유 파일이 같은 바이트로 남아 있어야 하며(`holder_changed:<file_id>`), 보유 파일은 격리하지 않는다. 다른 작품의 장이 한 사본 중간에 통째로 끼어 있고 그 장이 관계의 다른 파일에 이미 있을 때 쓴다(분리 입고가 필요 없다).
- **`merge-plan --build B --review R`**(읽기 전용): 리뷰가 이 후보를 승인했는지, build 보고의 manifest가 바뀌지 않았는지 확인하고 현재 파일로 후보를 다시 만들어 SHA를 대조한다. 기준본·다른 사본 쌍마다 **가장 최근의 비-legacy 판정**이 같은 바이트·현재 판정 정책 주 버전의 `merge_needed`여야 하며(이전 `merge_needed`를 뒤 판정이 바꾸면 거부), 쓴 판정 ID를 계획에 고정한다. 목적지는 build 보고에 고정된 경로(비어 있어야 함)이다. 이전 반영이 중단돼 목적지에 같은 SHA의 합본이 committed `house_ingest`로 이미 있으면 **재개**한다: 원본은 현재 위치(house 또는 격리)에서 읽어 후보를 다시 만들고, 이미 그 합본을 keep으로 격리된 원본은 완료로 두며, 남은 원본만 계획한다. `covered`이고 보호·대표·managed 판본·패치 이후 사람 관계가 없는 원본만 격리 목록에 넣고, 나머지는 사유와 함께 남긴다. 실행 수는 입고 1 + 격리 수다.
- **`merge-apply --plan P --build B --review R --confirm-count N --confirm-plan-sha256 SHA`**: root lock 안에서 계획을 다시 만들어 같아야 시작한다. Doctor·DB backup 뒤 후보를 temp의 `.merge_staging/`에 복사하고, 한 actual run(manifest에 후보와 모든 원본)으로 `house_ingest`한 뒤 격리 대상을 `trash_bin/merged_originals`로 `user_quarantine`한다(keep은 새 합본, keep 근거는 입고 operation, item은 `cleared`·`user_approval:merge:<후보 SHA 앞부분>`). 재개 실행은 입고를 건너뛰고 합본을 일반 keep으로 남은 원본만 격리한다. 끝나면 house 합본의 SHA와, 격리 위치의 원본으로 manifest에서 다시 만든 바이트를 대조하고 Doctor·index를 확인한다. 하나라도 실패하면 상태는 `needs_review`다. 영구 삭제는 다음 2단계 정리가 맡는다. 원본을 옮기기 전에 채택 증거(manifest·원본 SHA와 인코딩·합류 검토의 버려도 되는 구간)를 상태 DB 옆 `merge_proofs/<후보 SHA>.json`에 한 번만 쓴다.
- **합본 원본의 영구 삭제(2026-12-04 GPT Pro 리뷰 C1)**: `purge_preview`는 `user_approval:merge:` 격리마다 그 증거로 포함 판정을 다시 한다. 격리 위치의 원본을 기록된 인코딩·SHA로 읽어 지금 keep(계보로 바뀌었으면 바뀐 keep)과 대조한다. 기준본의 `removals`는 보유 파일이 같은 바이트의 활성 house 파일이고 잘라낸 글을 지금도 담고 있어야 한다. 막힌 사유는 `merge_proof_missing`·`merge_proof_invalid`·`merge_proof_other_bytes`·`merge_keep_not_in_house`·`merge_proof_unreadable`·`merge_holder_changed`·`merge_holder_lacks_text`·`merge_<포함 사유>`이고 원본은 격리함에 남는다. 웹 관리·격리 정리·2단계 배치가 모두 이 미리보기를 쓰므로 같은 규칙을 받는다. 증거 기록 이전에 채택한 합본은 `quarantine_review.py merge-record-proof --build B --review R`(그 후보로 만든 격리가 있어야 함)로 증거를 남긴다.
- **증거 보충(`merge-amend-plan`·`merge-amend-apply`)**: 합류 검토가 놓친 버려도 되는 구간을 채택 뒤에 더하는 승인 경로다. `merge-amend-plan --candidate C [--request R] [--output O]`(읽기 전용)는 그 합본의 격리 원본(`cleared`)마다 지금 증명 결과와 남은 줄(`merge-gaps`와 같은 줄 번호·본문)을 낸다. `R`(`{"kind": "merge_proof_amendment_request", "candidate_sha256", "reason", "disposable_spans"}`)을 주면 구간을 더한 증명 결과와 계획 SHA를 낸다. 구간은 합류 검토와 같은 형식·종류이고 격리 중인 원본만 이름 댈 수 있으며, 이름 댄 원본이 모두 증명돼야 적용할 수 있다(`still_not_proved`·`not_a_quarantined_original`). 버림 10% 상한은 원래 구간과 합쳐 적용한다. `merge-amend-apply --plan P --request R --confirm-count 1 --confirm-plan-sha256 SHA`는 다시 계획해 같을 때만 `merge_proofs/<후보 SHA>.amend-<SHA 앞 16자>.json`을 한 번 쓴다. 보충은 증거 파일의 SHA와 자기 구간·사유의 SHA에 묶여, 승인 뒤 고치면 영구 삭제가 `merge_proof_invalid`로 막힌다. 구간은 더하기만 한다(같은 줄은 나중 종류가 앞선다).

## 6. watermark와 `recall`

- sweep batch가 성공적으로 끝나고(`sweep-apply` 상태 `succeeded`) **남은 일이 없을 때만** 같은 transaction에서 `full_sweep`과 `incremental_recall` watermark를 탐지 정책 ID, 마지막 batch, sweep 시점의 최대 committed `house_ingest` operation ID로 올린다. 남은 일(`watermark_residue`): 판정하지 않은 `needs_ai` 쌍, 지도 없음으로 막힌 쌍, 지도 없는 활성 파일, 제목 묶음 초과, 판정하지 않은 미룬 격리, 계획에서 막힌 항목, 사후 확인 문제. 하나라도 있으면 watermark를 그대로 두므로 다음 실행이 같은 대상을 다시 본다(이미 판정한 쌍은 재사용). 같은 정책에서는 뒤로 가지 않는다(trigger).
- `sweep --recall`(2단계 증분 회수): 현재 탐지 정책의 `full_sweep` watermark가 없으면 거부한다(전체 sweep이 먼저). 기준점은 두 watermark 중 큰 값이고, 그 뒤에 입고된 활성 파일이 들어간 제목·내용 지도 후보만 본다. 1단계의 열린 검토 관계(`review_items`)는 해결이 아니므로 새 파일이 들어간 쌍이면 함께 읽는다(`stage3_sweep.sweep_report`). 패치 이전 관계·격리 operation은 넣지 않는다. 판정 batch는 `"source": "recall"`로 `sweep-assess`에 기록하고, 실행이 끝나면 `incremental_recall`만 올린다.

## 구현 순서와 인수

1. 버전 정립(1.6.0, 정책 묶음, normalizer 1.3.4) — 구현
2. 내용 지도 cache와 보강 일괄 작업(TXT·EPUB) — 구현
3. `sweep`·`pair-packet` — 구현
4. `sweep-assess`·`sweep-plan`·`sweep-apply` — 구현
5. `merge-build`·`merge-plan`·`merge-apply` — 구현
6. watermark·`sweep --recall` — 구현
7. **외부 리뷰**(아래) → 지적 반영
8. 소량 표본으로 운영 사본 리허설 → 전체 지도 보강 → 강화 sweep → AI 판정 → 승인 → 실행 → 2단계 정리

## 외부 리뷰 관문

실데이터에 대한 무거운 작업(전체 지도 보강, 강화 sweep, 실행) 전에 외부 리뷰를 한 번 받는다(2026-12-01 사용자 요구). 리뷰는 결함과 함께 **데이터 구조의 효율**을 본다. 강화 sweep 뒤에는 같은 전체 읽기를 다시 하지 않는 것이 목표이므로 다음을 묻는다.

- 내용 지도의 청크 규칙·버전 키가 앞으로의 정책 변경(일치율 기준, 누락·합본 판단, 형식 간 비교)을 재읽기 없이 감당하는가. 무엇을 더 저장해야 다음 전체 읽기를 피할 수 있는가(예: 회차 표지 위치, 원문 좌표 역매핑 anchor, EPUB 자산 SHA).
- cache와 상태 DB의 분리, 표본 역색인의 회수율, 저장 크기와 조회 비용.
- 판정 재사용 키와 정책 묶음 ID가 다음 sweep을 증분으로 만들기에 충분한가.

인수 기준: 같은 정책·SHA의 판정이 재사용되고 한쪽 SHA가 바뀌면 다시 판정된다. 패치 이후 사람 판정은 sweep이 번복하지 못한다. 합본은 manifest만으로 바이트가 재현되고, 원본은 coverage 증명이 있을 때만 격리된다. 보고에 후보 출처별 수, 기계 분류 수, AI가 읽은 쌍·문자 수, 판정별 수, 실행·보류 수를 남긴다.
