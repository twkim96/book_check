# 3단계 정기 sweep과 합본 절차 (1.6.0 설계)

> 상태: **부분 구현.** 버전 정립(1.6.0·`backend/policy_manifest.py`·normalizer 1.3.4)과 내용 지도 cache·보강(`backend/content_map.py`, 회귀 `public_tests/test_content_map.py`)이 구현됐다. `sweep`·`pair-packet`(`backend/stage3_sweep.py`, 회귀 `public_tests/test_stage3_sweep.py`)도 구현됐다. `file_pair` 판정·실행(`backend/stage3_cleanup.py`, 회귀 `public_tests/test_stage3_cleanup.py`)도 구현됐다. 합본(`backend/merge_candidates.py`, 회귀 `public_tests/test_merge_candidates.py`)과 watermark·`recall`도 구현됐다. 남은 것은 외부 리뷰와 실데이터 적용이다. 운영 주기는 [AI 직접 검토 운영](../operations/ai-review.md#운영-주기), 격리·판정 DB 관계는 [격리 정리 파이프라인](quarantine-review-pipeline.md), 합본의 원문 구간 규칙은 [중복 판정](../SPEC/duplicate-policy.md)과 [상보적 누락과 합본 후보](../operations/ai-review.md#상보적-누락과-합본-후보)가 기준이다. 진행은 [TODO](../TODO.md#보류된-설계와-계측)에서 관리한다.

## 목표

- `sweep`(3단계)과 `recall`(2단계 증분 회수)을 구현해 서재 전체 쌍의 관계를 한 번 정리하고, 그 결과를 다음 실행이 다시 읽지 않도록 정책 버전에 묶는다.
- 첫 실행은 **강화 sweep**이다(2026-12-01 확정). 부족한 데이터를 먼저 채워 전체 후보를 회수하고, 패치 이전 판정·관계를 재사용하지 않고 다시 판정한다.
- 상보적 누락(양쪽이 서로 없는 구간을 가진 같은 작품)의 합본을 일회성 감사 스크립트가 아니라 제품 명령으로 만든다.

## 1. 버전 정립

현재 버전이 흩어져 있어(서버 1.5.4, auditor 1.5.5, 쌍 정책 `1.5.5-copy-selection-v2`, normalizer 1.3.3, 정리 정책 `quarantine-cleanup-1.0`) batch가 어떤 기준으로 판정했는지 한 값으로 대조할 수 없다.

- 릴리스를 **1.6.0**으로 올린다(`library_server.SERVER_VERSION`).
- `backend/policy_manifest.py`가 판정에 영향을 주는 버전을 한 곳에 모은다: normalizer, fingerprint·fingerprint 정책, 쌍 정책·auditor, copy_selection, 본문 스케치, sweep 탐지 정책, AI 판정 정책. canonical JSON의 SHA가 **정책 묶음 ID**다.
- `review_batches.scope_json`과 `recall_watermarks.detection_policy_version`에 정책 묶음 ID를 남긴다. 탐지 정책이 바뀌면 watermark가 맞지 않아 full sweep이 필요하다는 신호가 된다.
- AI 판정 재사용 키는 기존대로 양쪽 raw SHA와 판정 정책 주 버전이다. 1.6.0 sweep의 판정 정책은 `sweep-1.0`, 2단계 정리 정책은 `quarantine-cleanup-1.0`을 유지한다.
- 감사 수정으로 좌표 규칙이 바뀌었으므로 normalizer를 **1.3.4**로 올린다. 운영 사본 대조에서 영향은 활성 파일 15건의 부·권 좌표뿐이고 다음 스캔이 다시 쓴다.

## 2. 데이터 보강 (강화 sweep의 선행 단계)

2026-12-01 운영 사본 기준으로 부족한 것:

| 부족분 | 규모 | 보강 |
| --- | --- | --- |
| 제목 독립 본문 스케치 | TXT 16,135개 중 82개만 보유, EPUB 0개 | 전체 TXT와 EPUB의 내용 지도를 계산해 저장(아래) |
| 현재 fingerprint 없는 활성 house 파일 | 139개 | 기존 감사 경로로 fingerprint 생성 |
| 미처분 격리의 기계 근거 없음 | 18건(`missing`) | `queue --compute`의 copy_selection 재계산을 sweep 근거로 사용(불변 근거 행은 그대로) |

### 내용 지도 (content map, 2026-12-01 결정)

무거운 전체 읽기를 다시 하지 않도록, 한 번 읽을 때 64개 스케치만이 아니라 본문 전체의 **내용 지도**를 남긴다. 이후 정책(일치율 기준·누락 판단·합본 후보)이 바뀌어도 지도에서 다시 계산하고, 파일은 경계 사례와 실제 합본 때만 다시 읽는다.

- **청크.** TXT는 기존 정규화(엄격 디코딩 → NFC → 공백 제거, `normalized_sha256`과 같은 흐름), EPUB은 기존 spine 순서 visible text(`inspect_epub_spine_text`의 정규화)를 쓴다. 문장 끝 문자 위치 중 앞 32자의 해시가 조건을 만족하는 곳에서 자르는 **내용 기준 청크**(경계 조건 1/24, 최소 128자, 최대 4,096자)로 나눈다. 2026-12-01 실제 표본 75개(TXT 60·EPUB 15, 약 290MB, 정규화 6,240만 자) 실측: 평균 청크 약 510자, 4개 프로세스로 3초, 실패 0건, cache 2.0MB(표본 역색인 15,095행). 전체(TXT 정규화 약 187억 자)는 cache 약 0.6~0.8GB로 추정한다. 경계 조건 1/12에서는 평균 약 320자, cache가 약 1.5배였다. 삽입·삭제가 있어도 그 주변 청크만 바뀐다. TXT와 EPUB이 같은 규칙이라 형식이 달라도 같은 본문이면 같은 청크가 나온다.
- **저장 위치.** 상태 DB가 아니라 `.dedup_state/content_maps.sqlite3`의 **내용 주소 cache**에 둔다. 키는 raw SHA와 지도 버전이라 파일 이동·이름 변경과 무관하게 유효하고, 상태 DB schema 변환이 필요 없다. 불변 증거가 아니므로 지워도 다시 만들 수 있다(다시 읽는 비용만 든다).
  - `maps`: raw SHA, 지도 버전, 형식, 상태, 인코딩, 정규화 SHA·길이, 청크 수, 청크 목록(64비트 해시와 길이의 압축 blob)
  - `postings`: 해시가 8로 나눠떨어지는 표본 청크의 역색인(제목 독립 후보 회수용). 많은 파일에 나오는 청크(공통 문구)는 조회 때 제외한다.
  - `failures`, `runs`: 실패 사유와 보강 실행 기록(재개·보고용)
  - `file_identities`: fingerprint가 없는 파일의 (dev, inode, 크기, mtime) → raw SHA. 재개 때 다시 읽지 않기 위한 것이며 경로는 저장하지 않는다.
- **쓰임.** 후보 회수(표본 청크 공유), 양방향 coverage와 순서(청크 위치), 상보적 누락(양쪽에 상대에 없는 연속 청크 구간), 합본 후보의 구간 위치, 단독 파일 오표제를 지도만으로 계산한다. 이 값은 후보와 분류 근거이며, 자동 처분의 동일성 증명은 기존 95% ordered-body 규칙(파일 재읽기)을 그대로 쓴다.
- **보강 실행.** 활성 house 파일마다 현재 지도 버전의 지도가 없으면 읽는다. 읽기 전후 identity가 같고 계산한 raw SHA가 fingerprint 기록과 같을 때만 저장한다(fingerprint가 없는 파일은 계산한 SHA로 저장). 정규화 SHA가 fingerprint와 다르면 실패로 남긴다. 상태 DB에는 쓰지 않는다. 재개 가능하고 파일 단위 병렬로 실행하며, 실패·예산 종료는 미검사로 보고한다. TXT 약 60GB(정규화 약 187억 자), EPUB 약 28GB를 한 번 읽는다.
- **명령.** `content_map.py backfill [--workers N] [--limit N] [--paths-file F] [--max-read-bytes N] [--retry-failed]`, `content_map.py coverage`(파일을 읽지 않는 적용 범위 보고). 상태 DB는 `mode=ro`로 한 번 읽는다. 동시 실행은 cache 옆 lock 파일로 막는다.
- 이 cache는 기존 `content_recall` 스케치를 대체한다. auditor의 run-local 스케치는 지도가 있으면 지도에서 후보를 얻도록 바꾼다.

## 3. `sweep` (읽기 전용 후보·분류)

`quarantine_review.py sweep`. 출력은 `periodic_sweep` batch의 inventory이며 DB를 바꾸지 않는다.

- **후보 회수**(합집합, 쌍마다 출처를 남김):
  1. 기존 auditor의 제목·core·좌표·alias 후보(서재 전체)
  2. 내용 지도 표본 청크의 제목 독립 후보(TXT·EPUB 전체)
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
- 분류 순서: 지도 없음 → `blocked`(`map_missing:left|right`) / 패치 이후 사람 decision → `human_decided` / 같은 쌍의 비-legacy `file_pair` 판정이 양쪽 raw SHA와 판정 정책 주 버전까지 같음 → `assessed`(다르면 `assessment_stale` 사유) / 양방향 coverage 5% 미만 → `no_relation` / 형식이 다름 → `format_preserved` / 정규화 동일 또는 양방향 95% 이상이고 보호 사유·상보적 누락 없음 → `auto_one_copy` / 그 밖 → `needs_ai`.
- `needs_ai` 사유: 보호 사유(`protected`·`representative`·`variant_mismatch`·`managed_variant`·`coordinate_conflict`·`legacy_relation`), 관계(`complementary`·`same_body`·`containment`·`partial_overlap`), 출처(`legacy_rejudge`·`title_independent`).
- `auto_one_copy`와 `needs_ai` 쌍은 파일을 공유하면 같은 `component`로 묶는다. 실행 계획은 성분 안의 모든 쌍에 사람 판정 veto를 다시 적용한다.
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

- **`sweep-assess --batch FILE`** (DB만): 입력은 `{"kind": "sweep_assessments", "inventory_sha256", "assessments": [...]}`. 쌍 판정은 `left_file_id`·`right_file_id`·양쪽 `*_raw_sha256`·`verdict`·`reason`·`preferred_file_id`(`one_copy_ok`는 필수)·`read_ranges`·선택 `evidence_path`/`evidence_sha256`이고, 3단계로 미룬 격리 판정은 2단계 형식(`operation_id`…)이다. root lock 아래에서 sweep을 다시 계산해 inventory SHA가 같아야 하고, 쌍은 `needs_ai`·`auto_one_copy`여야 한다. 하나라도 어긋나면 batch 전체를 거부한다. 통과하면 DB backup 1회 뒤 `periodic_sweep` batch(범위에 정책 묶음 ID·탐지 ID·sweep 수·판정받지 않은 `auto_one_copy` 쌍 목록)와 판정을 한 transaction에 쓴다. 쌍 판정의 정책은 `sweep-1.0`, 격리 판정은 2단계가 실행하므로 `quarantine-cleanup-1.0`이다.
- **`sweep-plan --batch ID`** (읽기 전용): 판정 쌍과 batch의 자동 쌍마다 양쪽 파일이 활성 house이고 fingerprint·실제 바이트·identity가 판정 때와 같은지 다시 해시한다. 패치 이후 사람 decision이 생긴 쌍은 막는다.
  - 자동 쌍은 TXT ordered-body 규칙(양방향 95%·copy_selection `policy_default`·`prefer_copy`·정규화 동일)을 파일로 다시 증명하고, keep은 copy_selection의 선호 쪽, 없으면 기존 house 보관본 선택 규칙으로 정한다. 증명이 안 되면 `ordered_body_proof_failed`로 막는다(다음 sweep에서 AI 대상). EPUB 쌍은 자동으로 다루지 않는다.
  - 버릴 쪽이 보호·대표·managed 판본이면 막는다(`discard_protected`·`discard_managed_member`).
  - 쌍 사이 규칙: 한 파일은 한 번만 격리(`discard_twice`), 다른 항목이 격리하는 파일을 keep으로 쓰지 않음(`keep_discarded_in_plan`), 같은 keep으로 모이는 파일들 사이에 패치 이후 사람 관계가 있으면 그 keep의 격리 전부(`human_veto_in_group`), 격리되는 파일의 관계 기록(`file_discarded_in_plan`).
  - 관리형 미리보기(`quarantine_preview`·`relationship_preview`)의 SHA를 항목에 고정한다. 같은 관계가 이미 있으면 `already`, 대표를 바꾸는 격리는 막는다.
  - 3단계로 미룬 격리 판정은 같은 batch의 2단계 계획(`operations`)으로 넣는다. 실행 SHA는 격리·관계 목록과 2단계 계획 SHA를 함께 고정한다.
- **`sweep-apply --plan FILE --confirm-count N --confirm-plan-sha256 SHA`**: 파일 SHA·확인 값·현재 계획 SHA가 모두 같아야 시작한다. 관계 → 쌍 격리 → 2단계 계획 순서로 기존 관리형 경로에 위임한다.
  - 관계는 `apply_relationship`이 `actor=user_approval`·batch·판정 ID로 기록한다. 사람 판정이 아니므로 다음 sweep이 다시 판단할 수 있고, 같은 바이트의 판정은 재사용된다.
  - 격리는 `apply_quarantine`이 `trash_bin/sweep_one_copy`로 옮긴다. item은 같은 commit에서 `cleared`(`user_approval:sweep:<batch>:<근거>`)로 생기고, 영구 삭제는 다음 2단계 정리(`plan --include-cleared`)가 맡는다. index는 격리마다가 아니라 끝에 한 번 갱신한다.
  - 중간 실패는 그 지점에서 멈추고 batch를 열어 둔다. 성공하면 batch를 닫고 결과를 남긴다.

## 5. 합본 절차 (`merge`)

2026-11-16 감사의 일회성 스크립트(후보 생성·검증·입고)를 `backend/merge_candidates.py`와 `quarantine_review.py merge-*` 명령으로 옮긴다. TXT만 지원하고 EPUB 합본은 보류(사람 검토)한다.

1. **구간 선택(AI)**: `packet`의 차이 구간을 읽고 기준본과 삽입 구간을 고른다. 입력은 원본 file ID·현재 raw SHA·인코딩, 원문 half-open 문자 좌표, 앞뒤 anchor, 선택 이유다. 연결 문장 생성·의역·요약은 받지 않는다.
2. **후보 생성(결정적)**: `merge-build`가 manifest만으로 후보 바이트를 만든다. 공백·줄바꿈도 원문 구간에서 가져온다.
3. **검증(결정적)**: 기준본이 정확히 재구성되는지, 삽입 구간마다 원본 바이트와 같은지, 기준본의 종결부가 그대로인지, 중복 삽입이 없는지 확인한다. 각 원본의 본문 전체가 합본에 순서대로 포함되는지 coverage를 계산한다. 반복·재배치로 설명되는 차이는 후보로 만들지 않는다.
4. **AI 합류 검토**: 회차 경계·중간과 마지막 회차·외전·작품 경계를 읽고 `merge_needed` 판정(후보 SHA 포함)을 `assess`로 기록한다.
5. **반영(관리형)**: 후보를 root lock·backup·actual-run manifest 아래 `house_ingest`로 기준본 폴더에 `[복구합본]` 이름으로 입고한다. coverage가 증명된 원본은 **둘 다** 합본을 keep으로 `user_quarantine`한다(2026-12-01 기본값). 증명되지 않은 원본과 보호·대표·managed 판본은 남기고 사유를 기록한다.
6. **완료 검증**: house의 합본을 manifest로 다시 구성해 바이트·SHA를 대조하고 Doctor·미완료 작업·index를 확인한다.

#### 구현된 합본 세부 (merge-candidates-1)

명령은 `quarantine_review.py merge-build`·`merge-plan`·`merge-apply`다. 2026-11-16 감사와 같은 **기준본 보존·삽입** 모델이다: 기준본 전체를 그대로 두고, 기준본의 줄 경계에 다른 사본의 원문 줄 구간을 끼워 넣는다.

- **manifest**: `{"kind": "merge_manifest", "base": {file_id, raw_sha256}, "insertions": [{"insert_at", "anchor_before"?, "donor": {file_id, raw_sha256}, "spans": [[start, end], ...], "reason"}]}`. 좌표는 엄격 디코딩한 원문(줄바꿈 원형 유지)의 문자 위치다. 삽입 위치는 오름차순이고 서로 달라야 한다.
- **`merge-build --manifest M --output-dir D`**(상태 DB 읽기 전용, 0700 비공개 디렉터리에 새 파일 2개): 모든 원본이 활성 house TXT이고 fingerprint·실제 바이트·identity가 manifest SHA와 같은지 확인한다. 거부 조건: 삽입 위치가 기준본 줄 경계가 아님, anchor 불일치, 다른 사본 구간이 줄 단위가 아님·BOM 포함·같은 구간 재사용, 삽입이 정규화 500자 미만, 삽입의 100자 탐침 절반 이상이 이미 기준본에 있음(반복 삽입). 후보는 UTF-8로 쓴다. 기준본 재구성(삽입 제거 후 원문과 동일)을 확인하고, 원본마다 후보에 대한 줄 정렬 coverage(99% 이상, 남은 차이 2,000자 이하면 `covered`)와 `merge_needed` 판정 누락을 보고한다.
- **AI 합류 검토**: 삽입 경계의 앞뒤 회차·중간과 마지막 회차·작품 경계를 읽고 `{"kind": "merge_join_review", "candidate_sha256", "accepted": true, "reason", "read_ranges"}`를 쓴다.
- **`merge-plan --build B --review R`**(읽기 전용): 리뷰가 이 후보를 승인했는지, build 보고의 manifest가 바뀌지 않았는지 확인하고 현재 파일로 후보를 다시 만들어 SHA를 대조한다. 기준본·다른 사본 쌍마다 같은 바이트의 `merge_needed` 판정이 있어야 한다. 목적지는 기준본 폴더의 `<이름> [복구합본].txt`(비어 있어야 함)이다. `covered`이고 보호·대표·managed 판본·패치 이후 사람 관계가 없는 원본만 격리 목록에 넣고, 나머지는 사유와 함께 남긴다. 실행 수는 입고 1 + 격리 수다.
- **`merge-apply --plan P --build B --review R --confirm-count N --confirm-plan-sha256 SHA`**: root lock 안에서 계획을 다시 만들어 같아야 시작한다. Doctor·DB backup 뒤 후보를 temp의 `.merge_staging/`에 복사하고, 한 actual run(manifest에 후보와 모든 원본)으로 `house_ingest`한 뒤 격리 대상을 `trash_bin/merged_originals`로 `user_quarantine`한다(keep은 새 합본, keep 근거는 입고 operation, item은 `cleared`·`user_approval:merge:<후보 SHA 앞부분>`). 끝나면 house 합본의 SHA와, 격리 위치의 원본으로 manifest에서 다시 만든 바이트를 대조하고 Doctor·index를 확인한다. 영구 삭제는 다음 2단계 정리가 맡는다.

## 6. watermark와 `recall`

- sweep batch가 성공적으로 끝나면(`sweep-apply`) 같은 transaction에서 `full_sweep`과 `incremental_recall` watermark를 탐지 정책 ID, 마지막 batch, sweep 시점의 최대 committed `house_ingest` operation ID로 올린다. 같은 정책에서는 뒤로 가지 않는다(trigger).
- `sweep --recall`(2단계 증분 회수): 현재 탐지 정책의 `full_sweep` watermark가 없으면 거부한다(전체 sweep이 먼저). 기준점은 두 watermark 중 큰 값이고, 그 뒤에 입고된 활성 파일이 들어간 제목·내용 지도 후보만 본다. 1단계가 현재 바이트로 이미 후보로 만든 쌍(`review_items`)과 패치 이전 관계·격리 operation은 넣지 않는다. 판정 batch는 `"source": "recall"`로 `sweep-assess`에 기록하고, 실행이 끝나면 `incremental_recall`만 올린다.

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
