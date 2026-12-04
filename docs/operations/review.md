# 사람 검토·복원·삭제

## 먼저 볼 근거

review 목록 수와 실제 이동 파일 수를 구별한다. 현재 경로/source, current fingerprint, raw/normalized/EPUB 증거, 좌표·작가·보호/대표, journal 상태, 물리 queue path와 Doctor를 함께 본다. [자동/수동 정책](../SPEC/duplicate-policy.md)이 판정 기준이다.

편수·완결·크기 역전, 개정판·성인판·주인공 차이 표시는 본문 확인 단서다. 파일명 숫자가 더 크거나 같은 앞 preview라는 이유만으로 오탐·중복을 확정하지 않는다. 명시 작가 충돌, 다른 권·분할 회차와 alternate format도 구별한다. 약한 metadata-only 또는 decode 실패만으로 파일을 삭제하지 않는다.

bounded 감사의 completed·coverage_limited·stop_reasons·input_changes와 읽기 한계를 같이 보고한다. 오탐 감사는 중복인데 미처리, 강한 중복인데 수동 검토, 비중복인데 리뷰, 비중복인데 실제 격리로 나눠 근거를 기록한다.

“AI가 직접 검토해줘” 요청은 [AI 직접 검토 운영](ai-review.md)을 따른다. 비교·복원 구성요소나 기계 비교의 완료만으로 AI 본문 검토를 완료했다고 보고하지 않는다.

## 관계 목록과 판정

CLI는 기본 preview이며 실제 변경에는 `--run`이 필요하다. FILE_ID/REVIEW_ID는 현재 DB 조회값으로 바꾼다.

```bash
PYTHONPATH=backend .venv/bin/python backend/dedup_decisions.py list --state pending
PYTHONPATH=backend .venv/bin/python backend/dedup_decisions.py list --state pending --file-id FILE_ID
PYTHONPATH=backend .venv/bin/python backend/dedup_decisions.py list --state pending --classification decode_lossy
PYTHONPATH=backend .venv/bin/python backend/dedup_decisions.py review add --candidate-id FILE_ID --reference-id FILE_ID --classification manual_review
PYTHONPATH=backend .venv/bin/python backend/dedup_decisions.py decide --review-id REVIEW_ID --candidate-id FILE_ID --reference-id FILE_ID --verdict distinct_work
PYTHONPATH=backend .venv/bin/python backend/dedup_decisions.py defer --review-id REVIEW_ID
```

최종 판정은 `same_content`, `same_work_distinct_variant`, `distinct_work`; defer는 review state다. 판정 취소(`cancel`, 웹 관계 취소)는 한쪽 파일이 격리·폐기돼 비활성이면 거부된다. 대표 교체는 house의 활성 관리 파일만 받는다. 실제 판정은 현재 양쪽 fingerprint에 묶이며 파일 내용이 바뀌면 새 검토가 필요하다. 일반 웹 관계 모달은 [관리 UI 계약](../SPEC/library-ui.md#관계-판정과-격리)을 따른다.

## 실제 파일 처리함

사용자가 검토 파일 자체를 `txt_temp/review_actions/house/` 또는 `delete/`로 **이동**하고 평소 Folderling 버튼을 누르면 관리형 작업으로 처리한다. 이름 목록을 넣는 기능이 아니다.

- house: house 출신은 원위치, temp 출신은 일반 입고. 현재 raw SHA pair에 사람 보존 판정을 남겨 같은 내용의 재검토를 억제한다.
- delete: 대표를 보존하고 `user_discard_quarantine`으로 논리 삭제한다. 즉시 unlink하지 않는다.
- tracked 원본을 남긴 복사는 거부한다. 기존 ID는 SHA/operation 근거로 재결합하고 DB 밖 일반 파일은 새 ID를 만든다. 원래 경로가 없고 dev·inode가 같은 tracked 파일은 이름 변경으로 본다(바이트가 같은 다른 사본이 남아 있어도 같다). 승인된 AI 배치(`review_batch.py`)가 옮긴 파일은 배치가 기록한 file ID·SHA와 맞을 때만 인수한다.
- 두 inbox는 일반 스캔에서 제외되며 Finder metadata는 입력으로 처리하지 않는다.

AI가 판정하고 사용자가 한 번 승인한 열린 검토 배치의 `accept`는 `review_batch.py apply`가 처리함 `house`로 옮기고, 사람이 옮긴 것과 같은 경로로 입고된다. 배치의 `discard`는 처리함을 거치지 않고 같은 apply에서 관리형 격리 뒤 관리형 영구 삭제로 지운다([열린 검토 정리](ai-review.md#열린-검토-정리-2단계)).

legacy `pass/`를 새 승인 입력으로 사용하지 않는다. 원버튼의 backup/Doctor/승인 절차는 [실행 안내](folderling.md)에 있다.

## 복원

`restore_suspects.py --dry-run`은 legacy log preview를 지원하지만 실제 복원에는 managed DB와 journal이 필요하다. file/review ID로 관계를 확인하고 저장된 원래 목적지를 계획한다.

```bash
PYTHONPATH=backend .venv/bin/python backend/restore_suspects.py --file-id FILE_ID --dry-run
PYTHONPATH=backend .venv/bin/python backend/dedup_decisions.py discard --review-id REVIEW_ID
```

`restore_suspects.py`는 모르는 인자나 값이 빠진 인자를 거부한다(오타가 범위 제한을 풀지 않는다). 검토 처리함 `delete`로 옮긴 파일이 보호·대표면 claim과 실행 직전 모두 거부한다. 검토 큐 목록을 물리 카테고리로 보면 그 폴더의 DB 연결 파일이 route와 함께 보인다.

두 CLI 모두 이동 직전 대상 파일을 새 run의 manifest와 대조하고(manifest에 없는 파일은 거부), discard는 lock 안에서 쌍을 다시 읽으며, 끝난 뒤 Doctor가 깨끗할 때만 run을 성공으로 닫는다. `restore_suspects.py --run`도 같은 방식으로 Doctor·새 backup 뒤 일회성 actual run을 승인하고, 복원할 queue 파일 전부의 manifest를 만든 run으로 되돌린다(`--house` 필요). `dedup_decisions.py`의 decide·cancel·correct·protect·representative `--run`은 실행 전 Doctor와 새 backup을 거친다. `dedup_decisions.py discard --run`은 웹 격리와 같은 관리형 경로다: Doctor·새 backup 뒤 일회성 actual run을 승인하고, 버릴 파일과 keep의 manifest를 만든 run으로 옮긴다(원 큐 이동의 run을 재사용하지 않는다). keep은 house 파일이어야 한다. `ai_review_tools.py`는 근거를 얻지 못하면 종료 코드 1을 낸다.

`restore_suspects.py --run`과 `dedup_decisions.py discard --run`은 실행마다 한 번 root lock 안에서 Doctor가 깨끗한지 확인하고 새 DB backup(`before_queue_restore_*`·`before_human_quarantine_*`)을 만든다. 출력에 backup 경로가 남는다. discard는 keep이 house 파일인지, 양쪽의 dev·inode·size·mtime이 기록과 같은지 다시 확인한다. queue 파일 조회는 NFC 경로로 한다. house review 이동을 되돌리는 `queue_restore`가 중단되면 recovery가 house root를 목적지로 인정해 queue로 rollback한다.

house 복원은 관계를 distinct/variant로 닫고 원래 빈 경로로 복원한다. `same_content`는 비대표 격리를 preview하며 다른 pending/deferred 관계가 남으면 discard를 거부한다. 웹 quarantine 복원은 현재 활성 비교 파일과 distinct verdict를 함께 저장한다. 목적지 충돌은 덮어쓰기나 자동 suffix로 해결하지 않는다. [현재 identity 재검증](../SPEC/state-and-index.md#identity와-ctime-보정)을 통과한 계획만 실제 적용한다.

### 검토한 같은 작품의 보관본 교체

명시 승인된 AI 검토로 격리 사본을 우선 보관할 때는 `library_management.preferred_copy_preview`를 사용한다. 이 개발·운영 경로는 현재 양쪽 raw SHA와 검토 증거 SHA·선택 사유·빈 목적지를 계획에 묶고, 보호·대표·managed 판본은 거부한다. 일반 웹의 distinct/variant 복원과 구별하며 `distinct_work`나 사람 관계 decision을 만들지 않는다. 미리보기부터 기존 보관본 격리까지의 실행은 `library_management.apply_preferred_copy`가 한 번에 수행하며, 격리 정리 2단계의 `apply`가 이를 사용한다.

실행기는 root lock 안에서 Doctor·DB backup·현재 양쪽 manifest와 같은 계획 SHA를 확인한 뒤 기존 `user_quarantine_restore` journal로 우선 사본을 house에 복원한다. 이어 기존 보관본을 `user_quarantine`으로 격리하며 새 보관본의 같은-run 복원 operation을 keep 근거로 사용한다. 기존 사본을 덮어쓰거나 영구삭제하지 않는다. 중단 때 두 journal의 상태를 확인하고 기존 복구 절차를 적용한다. 성공 후 양쪽 원문 SHA, Doctor와 프로젝트·house·확장 인덱스를 확인한다. 이 명시적 처분 경로가 자동 keep 선택 규칙이나 일반 웹 교체 기능을 추가한 것은 아니다.

### 검증한 합본의 서재 반영

이 절차는 `quarantine_review.py merge-build`·`merge-plan`·`merge-apply`로 구현돼 있다. 원본 조건·포함 증명의 예외·대표 인계를 묶은 현재 계약은 [3단계 설계 5장의 현재 계약](../design/stage3-sweep.md#5-합본-절차-merge)이고, 아래는 실행 흐름의 요약이다.

합본 후보와 원문 구간 manifest·합류 검토의 SHA를 고정하고, 현재 file ID로 모든 원본의 SHA를 다시 확인한다. 기준본과 다른 사본 쌍마다 가장 최근 판정이 같은 바이트의 `merge_needed`여야 한다. 검토용 후보는 비공개 감사 경로에 그대로 보존하고, root lock과 DB backup 아래 temp의 `.merge_staging/`에 사본을 준비한다. 그 사본과 원본을 한 actual-run manifest에 넣고 기존 `house_ingest`로 기준본 폴더의 빈 목적지(`<이름> [복구합본].txt`)에 입고한다. 그다음 **포함이 증명된 원본은 기준본과 다른 사본 모두** 새 합본을 keep으로 `user_quarantine`한다(`trash_bin/merged_originals`, keep 근거는 입고 operation). 증명은 순서대로 들어 있는 줄에 교정·반복 줄·버려도 되는 구간·잘라낸 구간의 예외를 적용한 것이다. 보호·대표·판본 멤버 원본은 대표를 합본에 넘길 수 있을 때 격리된다. 포함 증명이 안 된 원본, 대표를 넘길 수 없는 원본, 다른 인코딩으로 읽히는 글을 대체 문자로 잃은 원본, 사람 관계가 있는 원본은 서재에 남기고 사유를 계획에 적는다. 영구 삭제는 이 절차가 하지 않는다. 중단되면 같은 `merge-plan`이 이미 입고된 합본과 이미 격리된 원본을 알아보고 남은 단계만 계획한다.

완료 검증은 실제 house 합본을 현재 원본 file ID의 구간들로 다시 구성해 바이트·SHA와 대조하고, 기준본 보존·후속 본문·회차 경계·중복 삽입, Doctor·미완료 journal과 프로젝트·house·확장 인덱스를 확인한다. 원래의 미리보기 등 본편과 분리하기로 한 외전은 별도 파일로 입고한다. 원본의 해독 불가 바이트를 보존한 경우 이를 정상 텍스트로 교정했다고 보고하지 않는다. 이 명시 승인 실행은 자동 병합·자동 keep 선택 규칙이나 일반 웹 기능을 추가하지 않는다.

## 격리와 영구 삭제

자동 중복 격리는 bytes를 복구할 수 있는 단계다. 영구 삭제의 파일 검증과 journal은 공통이지만, 대상 선택·계획 확인·새 backup/manifest 생성은 실행 경로에 따라 다르다. **선택한 대상만 삭제하고 수량·용량·계획 SHA를 확인해야 하는 작업은 웹 관리의 격리 보관함을 사용한다.** 격리 정리 2단계의 `quarantine_review.py apply`도 같은 관리형 경로(`purge_preview`·`apply_purge`)를 쓴다. 승인한 cleanup plan의 미리보기 SHA와 일치해야 하고, 경로의 root lock 안에서 새 계획과 다시 대조한 뒤 실행한다([AI 직접 검토 운영](ai-review.md#격리-정리-절차-2단계)).

### 공통 안전 검증과 journal

- quarantine journal/plan과 현재 파일의 SHA·소유권·identity가 맞는다.
- 중복 pair의 현재 keep은 house에 활성 상태로 보존되고 필요한 내용 증거가 다시 성립한다. exact는 현재 keep raw SHA도 다시 같다.
- 사람 승인 격리의 과거 대표가 이동·교체된 경우에는 별도 승인 작업으로 이미 committed된 revalidation group의 양쪽 identity·SHA와 승인 plan SHA 근거를 재검증한다. purge 자체가 이 승인 근거를 새로 만들지는 않는다.
- standalone user discard에는 keep이 없으므로 사용자 처리함 판정과 별도 purge 승인·quarantine 소유권이 필요하다.
- 보관 증거는 원 격리 journal이며, rollback된 복원이 다시 만든 사본과 비활성 격리본의 device-only drift만 예외로 인정한다([identity 규칙](../SPEC/state-and-index.md#identity와-ctime-보정)). `human_quarantine`의 keep도 no-follow·단일 link로 읽고 dev·inode·size·mtime·raw SHA를 대조한다. 짝이 있는 `user_quarantine`의 keep은 승인 당시 raw SHA가 있으면 identity가 같아도 항상 SHA를 다시 대조한다.
- 합본 원본(`user_approval:merge:`)은 채택 증거로 포함 판정을 다시 해야 지운다. 증거가 없거나, 지금 keep이 원본을 담지 못하거나, 잘라낸 글의 보유 파일이 바뀌면 막힌다([합본 원본의 영구 삭제](../design/stage3-sweep.md)).
- CLI 후보는 이미 복원되거나 영구 삭제된 격리를 제외한다. 다시 격리된 파일은 최신 격리 operation이 맡는다.
- unlink 전에 개별 `quarantine_purge` journal을 남긴다. unlink와 DB 기록 사이 중단도 recovery할 수 있다. 이 journal이 삭제된 bytes를 복원해 주는 것은 아니다.

### 웹 관리: 선택 대상과 계획 확인

1. [관리 화면](../SPEC/library-ui.md)의 격리 보관함에서 삭제할 항목을 명시 선택하고 **선택 N개 영구 삭제**를 연다. preview의 대상 목록·수량·용량·계획 SHA를 확인한 뒤 별도 **영구 삭제 실행**으로 승인한다.
2. 실행 차례에 같은 선택 `operation_ids`를 재검증하고 `confirm_count`와 `confirm_plan_sha256`를 현재 계획과 비교한다. 계획이 달라지거나 안전 검증이 막히면 실행하지 않으며 다시 preview와 확인이 필요하다.
3. Doctor를 확인하고 새 DB backup과 삭제 대상·keep의 manifest를 준비한 뒤, 해당 actual-run과 개별 purge journal로 실행한다.
4. 완료 후 integrity·Doctor·선택 대상 잔여와 작업 결과를 확인한다.

### CLI: 기간 조건에 맞는 후보 전체 재조회

`dedup_recover.py purge`의 기본 preview는 그 시점에 `--older-than-days` 조건에 맞는 후보 목록을 보여준다. 기본값 30일은 후보 필터이며 자동 예약 삭제가 아니다.

**`--run`은 실행 시 mutation lock 안에서 기간 조건에 맞는 후보 전체를 다시 조회한다. 이전 preview의 선택 목록·수량·계획 SHA를 고정하거나 비교하지 않으므로, 같은 기간 옵션을 사용해도 preview와 실행 대상이 달라질 수 있다.** `--ack-user-approved`는 이 실행 범위의 영구 삭제 승인일 뿐 이전 preview에 실행 대상을 묶지 않는다.

CLI purge는 새 backup이나 manifest를 만들지 않는다. 기존 quarantine 증거와 현재 파일·keep을 검증하고 개별 purge journal을 남기는 경로다. 일부 후보만 선택하거나 확인한 계획으로 범위를 제한해야 하면 위의 웹 관리 경로를 사용한다.

```bash
# 현재 기간 조건의 후보 목록 조회
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py purge --older-than-days 30
# 실행 시 다시 조회되는 기간 조건 후보 전체의 영구 삭제를 승인한 경우에만 실행
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py purge --older-than-days 30 --ack-user-approved --run
```

CLI 완료 후에는 integrity·Doctor와 실행 결과의 `purged` 목록을 확인한다. 두 경로 모두 삭제 후 bytes는 복구할 수 없고 DB identity·fingerprint·기존 quarantine·purge 이력은 남는다.

## 이미 직접 삭제된 검토 파일

```bash
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py ack-missing-review
```

committed review 이동, active queue, 비대표·비보호, unfinished 없음, 관리 trash_bin 경로인 missing 항목만 후보로 본다. 확인 후 `--ack-user-approved --run`을 붙이면 backup 뒤 inactive/superseded provenance를 남긴다. 일반 house missing이나 출처 불명 missing을 삭제로 추정하지 않는다.

## 과거 감사 도구

`backend/run_house_cleanup_once.py --scope all-pending`은 사람 inbox 확장 계획이며 자동 삭제 권한을 넓히지 않는다. 고정 운영 수량은 현재 계획으로 다시 계산한다. 1.4.4 고정 ID 정리 runner와 legacy marker 도구는 [제한 안내](../../tools/legacy/README.md)를 따른다.
