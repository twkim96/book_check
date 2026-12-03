# 격리 정리 파이프라인 재설계

> 상태: **부분 구현.** `queue`·`packet`, schema 20 테이블·migrator(backfill 포함), writer 연결, `assess`·`plan`·`apply`가 구현됐다. 운영 DB는 2026-12-01 schema 20으로 변환했다. `recall`·`sweep`은 `codex/stage3-sweep`에 구현됐고(실데이터 적용 전) 설계는 [3단계 sweep과 합본](stage3-sweep.md)에 있다. review_routing 호환은 미구현이다. 변환 절차는 [상태 유지보수](../operations/state-maintenance.md#schema-19--20-격리-정리-파이프라인)에 있다. 운영 주기와 오늘 사용할 절차는 [AI 직접 검토 운영](../operations/ai-review.md#운영-주기)에 있고, 이 문서는 그 절차를 받칠 DB 관계와 도구를 정의한다. 구현·인수 여부는 [TODO](../TODO.md#보류된-설계와-계측)에서 관리한다.

## 왜 바꾸나

2단계(격리 정리)에서 AI가 확인할 대상을 DB만으로 정할 수 없다. 2026-11 기준 운영 DB 읽기 전용 조사 결과는 다음과 같다.

| 문제 | 현재 상태 |
| --- | --- |
| 격리 근거가 operation에 연결되지 않음 | `operations`에는 discard/keep file·fingerprint·SHA가 있다. 분류·일치율은 같은 파일 쌍의 `review_items`(본문 격리의 94%)나 캐시인 `pair_cache`(87%)에서 찾아야 한다. review evidence에 operation ID가 있는 경우는 3,527건 중 20건이다. |
| 판정 당시 정책이 기록되지 않음 | operation과 actual run에 auditor 버전·설정 해시가 없다. 같은 쌍의 `pair_cache` 버전이 여러 개면(4%) 어느 판정으로 이동했는지 모호하다. |
| 근거가 단방향뿐 | 본문 격리 근거는 버릴 쪽 → 남길 쪽 일치율뿐이다. 양방향·copy_selection 결과는 3,527건 중 2건이다(v2 도입 전 격리). 그래서 매 정리마다 전체 본문을 다시 비교한다. |
| 처리 상태가 폴더 이름 | 검토 전·AI 보류·폐기 승인은 `trash_bin/` 하위 폴더명과 자식 operation 유무로만 구분된다. |
| AI 판정이 DB 밖 | `review_routing.record_ai_review_assessment`는 활성 actual run(backup·manifest)을 요구한다. 그래서 감사 판정 대부분은 감사 폴더 JSON에만 남고, 다음 정리가 이미 본 쌍을 걸러내지 못한다. |
| 계보 조회 비용 | `operations.parent_operation_id`·`file_id`·`keep_file_id`에 인덱스가 없다. keep이 바로 활성인 경우는 97.6%, 1~4단계 체인은 577건, 끊긴 체인은 30건이다. |

결과적으로 2026-11-16 감사는 2,273쌍을 다시 기계 비교했고, 산출물이 4,114개 파일·7.6GB였으며 감사 전용 스크립트를 새로 작성했다. AI 심층 검토 519쌍 중 73%가 서재 파일끼리의 관계(3단계 범위)였다.

## 원칙

- 불변 증거인 fingerprint·manifest·operation journal은 그대로 둔다. 새 테이블은 append-only 기록과 그 위의 상태 projection이다.
- 파일 변경은 기존 관리형 경로(웹 영구 삭제, `preferred_copy`, 관리형 복원, 합본 반영)만 사용한다. 새 도구는 큐·근거·계획·판정 기록만 담당한다.
- AI는 큐에 오른 항목만 읽는다. 판정 재사용 키는 **양쪽 현재 raw SHA + 판정 정책 버전**이다.
- AI 의견만으로 사람 관계(`decisions`)를 만들지 않는다. 관계는 사용자가 승인한 실행 목록에서만 생긴다.

## DB 관계 (schema 20, 추가만, 구현됨)

구현에서 설계에 더한 것: `quarantine_evidence.evidence_source`(`commit`·`review_items`·`pair_cache`·`none`), `quarantine_item_events.assessment_id`, `ai_assessments.legacy_route`·`legacy_json`(옛 review 판정 원문 보존, `verdict=legacy_route`), `review_batches.kind`의 `migration_backfill`, `ai_assessments(operation_id)`·`quarantine_items(state)` 인덱스, `quarantine_evidence.copy_selection_preferred_role`·`copy_selection_status`·`forward_source_chars`·`reverse_source_chars`(commit 근거도 동일성 규칙 전체로 다시 판정할 수 있게: 비교 미완료·길이·불일치 상한), `quarantine_intents`(관리형 단계 사이 중단에 대비한 불변 의도 기록: 커밋 직전 격리의 승인된 최초 상태, 두 번째 이동이 남은 보관본 교체). 대상 action은 `user_quarantine`·`exact_quarantine`·`human_quarantine`이다. 쓰기 primitive는 `backend/quarantine_pipeline.py`(호출자 transaction 필수)이고, 변경 규칙은 trigger가 강제한다.
  - 근거·이벤트·AI 판정·batch의 update/delete를 거부한다. 기존 키 위의 INSERT(`INSERT OR REPLACE` 포함; SQLite는 REPLACE에서 DELETE trigger를 부르지 않는다)도 거부한다.
  - 근거와 item은 committed 격리 operation에만 생긴다. 근거는 그 operation의 discard·keep file과 양쪽 fingerprint가 같아야 한다.
  - 이벤트는 committed 격리에 대해서만 들어간다. 첫 이벤트는 item이 없을 때만, 이후 이벤트는 현재 상태에서 시작해야 하고 종료 상태 뒤에는 쓸 수 없다. item 생성·상태 변경은 직전 이벤트가 같은 전이일 때만 허용된다.
  - 종료 상태(`purged`·`restored`) item은 모든 열이 고정된다. `transition_item`도 종료 item을 거부한다.
  - 완료된 batch와 batch의 범위·출처(schema·도구·정책·commit·DB identity)는 바뀌지 않는다.
  - recall watermark는 같은 정책에서 후퇴할 수 없고, 삭제·scope 변경·재삽입도 거부한다.
  - `validate_schema`는 이 trigger와 인덱스가 모두 있는지 확인한다.

```text
operations (기존, 불변 journal)
  │ 1:1                         1:1
  ├── quarantine_evidence   ── 격리 당시 판정 근거 (불변)
  └── quarantine_items      ── 현재 처리 상태 projection
          │ 1:N
          └── quarantine_item_events  ── 상태 전이 이력 (append-only)

ai_assessments (append-only) ── subject: 격리 operation 또는 파일 쌍
  ├─ N:1 review_batches       ── 한 번의 정리/sweep 단위
  └─ 0..1 decisions (기존)     ── 사용자가 승인한 복원에서만 연결

recall_watermarks ── 증분 회수·정기 sweep의 진행 기준
```

### `quarantine_evidence` (격리 operation당 1행, 불변)

격리 commit과 같은 transaction에서 기록한다. update/delete는 trigger로 거부한다.

| 열 | 내용 |
| --- | --- |
| `operation_id` PK/FK | `operations`의 `user_quarantine`·`exact_quarantine` |
| `discard_file_id`, `keep_file_id`, `discard_fingerprint_id`, `keep_fingerprint_id`, `discard_raw_sha256`, `keep_raw_sha256` | operation 값을 근거 행에 고정 |
| `classification`, `auditor_version`, `configuration_hash`, `pair_policy_version` | 이동을 승인한 판정과 정책 |
| `coordinate_mode`, `keep_selection_policy` | 좌표 관계와 keep 선택 이유 |
| `forward_coverage_ppm`, `forward_max_gap_chars`, `reverse_coverage_ppm`, `reverse_max_gap_chars` | 양방향 증거. exact는 NULL |
| `copy_selection_version`, `copy_selection_action`, `gaps_json` | copy_selection 결과와 차이 구간(정규화 좌표·내용 SHA·종류, 상한 있는 크기) |
| `evidence_sha256`, `completeness` | 행 내용 해시와 `full`·`one_direction`·`backfilled`·`missing` |

copy_selection v2는 이동 직전에 이미 계산되므로 추가로 파일을 읽지 않는다.

### `quarantine_items` (격리 operation당 1행, 상태)

| 열 | 내용 |
| --- | --- |
| `operation_id` PK/FK | |
| `state` | `pending_ai` → `cleared`(영구 삭제 가능) · `hold_merge` · `restore_planned` · `human_review` · `blocked` → `purged` · `restored` |
| `state_reason`, `current_keep_file_id`, `lineage_json` | 현재 활성 keep까지의 계보와 끊김 사유 |
| `last_assessment_id`, `updated_at` | |

상태 변경은 `quarantine_item_events`(operation_id, from, to, reason, batch_id, actor, created_at)에 append한다. purge·restore 경로는 기존 journal을 쓴 뒤 같은 transaction에서 상태를 전이한다. 폴더명은 물리 배치일 뿐 상태 원본이 아니다.

### `ai_assessments` (append-only)

| 열 | 내용 |
| --- | --- |
| `assessment_id`, `batch_id` | |
| `subject_kind`, `operation_id` | `quarantine_op`(2단계) 또는 `file_pair`(증분 회수·3단계) |
| `left_file_id`, `right_file_id`, `left_raw_sha256`, `right_raw_sha256` | 판정 시점 현재 SHA |
| `verdict` | `one_copy_ok`, `keep_direction_wrong`, `both_preserve_variant`, `distinct_work`, `merge_needed`, `foreign_insert`, `technical_unresolved`, `human_needed` |
| `preferred_file_id`, `reason` | |
| `read_ranges_json` | AI가 실제 읽은 파일·구간 |
| `machine_evidence_sha256`, `evidence_path`, `evidence_sha256` | 근거 packet과 상세 파일 |
| `policy_version`, `tool_version`, `created_at` | |

재사용 조건은 양쪽 현재 raw SHA가 기록과 같고 `policy_version`의 주 버전이 같은 것이다. 기존 `review_items.evidence_json.ai_review_assessment`는 읽기 호환으로 유지하고, `review_routing`은 두 위치를 모두 조회한다.

### `review_batches`

`batch_id`, `kind`(`quarantine_cleanup`·`periodic_sweep`), `scope_json`, `inventory_sha256`(대상 operation ID·SHA 목록), DB 식별(schema·main identity), 코드 commit, 시작·종료, 결과 수, 보고서 경로. 감사마다 운영 DB 전체 사본(약 570MB)을 만드는 대신 대상 inventory를 고정하고 실행 직전에 다시 대조한다.

### `recall_watermarks`

`scope`(`incremental_recall`·`full_sweep`), `detection_policy_version`, `last_batch_id`, `covered_ingest_operation_id`(이 ID까지의 `house_ingest`를 검사함), `updated_at`. 탐지 정책 버전이 바뀌면 full sweep이 다시 필요하다는 신호가 된다.

### 인덱스

`operations(parent_operation_id)`, `operations(file_id, action)`, `operations(keep_file_id)`, `review_items(candidate_file_id, reference_file_id)`, `ai_assessments(left_file_id, right_file_id)`.

## 도구: `backend/quarantine_review.py`

| 명령 | 쓰기 | 역할 |
| --- | --- | --- |
| `queue` (구현) | 없음 | 처분되지 않은 격리 operation(schema 19에서는 purge·restore 자식이 없는 committed `user_quarantine`·`exact_quarantine`)을 읽기 전에 분류: `auto_clear`(exact이거나 양방향 근거·copy_selection 정상·keep 활성·보호 충돌 없음), `needs_ai`(사유 목록), `blocked`. inventory와 SHA 출력 |
| `packet --op ID` (구현) | 없음 | AI용 요약: identity·계보·근거·보호/관계·이전 판정, 그리고 차이 구간을 원문 좌표로 역매핑한 발췌(앞뒤 문맥·회차 경계, 문자 상한). 더 필요하면 기존 `ai_review_tools.py`로 확대 |
| `assess --batch FILE` | DB만 | 판정 묶음을 `ai_assessments`와 상태 전이로 기록. root lock 아래 batch당 backup 1회. 현재 파일 SHA 재확인 |
| `plan --batch ID` | 없음 | 판정에서 실행 목록 생성: 영구 삭제, 교체(`preferred_copy`), 복원+관계, 합본 보류, 사람 검토. 수량·용량·plan SHA 출력 |
| `apply --plan FILE --confirm-count N --confirm-plan-sha256 SHA` | 파일+DB | 기존 관리형 경로에 위임. 새 mutation primitive를 만들지 않음 |
| `recall --since-watermark` | 없음 | 2단계 선택 항목: 이번 기간 입고 파일 × 서재의 제목 독립 후보(`content_recall`) 중 1단계가 후보로 만들지 않았고 유효한 판정·관계가 없는 쌍 |
| `sweep` | 없음 | 3단계: 서재 전체 쌍. 같은 제외 규칙을 적용하고 결과를 `file_pair` 판정 대상으로 낸다. AI 판정이 없는 `user_approved_discard` 폴더 근거 `cleared` 격리도 `quarantine_op` 판정 대상으로 함께 낸다(결정 사항 5) |

`queue`와 `packet`이 지금 AI가 매번 손으로 하던 7단계 확인(격리 기록, 현재 identity, 계보, 근거, 보호, 이전 판정, 같은 keep의 다른 격리)을 대신한다.

### 구현된 `assess`·`plan`·`apply` (`backend/quarantine_cleanup.py`)

- **`assess --batch FILE [--compute]`** (DB만): root lock 아래에서 actual run, 미완료 operation과 operation group이 없을 때만 실행한다. 입력에 `inventory_sha256`이 있으면 현재 inventory와 같아야 한다(다르면 `queue`부터 다시). 현재 keep이 없는 항목의 판정은 거부한다(2026-12-04 전에는 `sweep_deferred` 항목도 거부했다). 현재 파일을 다시 해시한 `queue`와 대조해 판정마다 operation, 현재 keep, 양쪽 raw SHA, verdict, 사유, (있으면) 근거 파일 SHA를 확인한다. 하나라도 어긋나면 batch 전체를 거부한다. 통과하면 batch당 DB backup 1회 뒤 한 transaction에서 `review_batches`와 `ai_assessments`를 쓰고 item을 옮긴다. `queue`의 `auto_clear` 중 `pending_ai`인 항목은 `cleared`(`actor=system`)가 된다.
  - 판정과 상태: `one_copy_ok` → `cleared`; `keep_direction_wrong`·`both_preserve_variant`·`distinct_work` → `restore_planned`; `merge_needed`·`foreign_insert` → `hold_merge`; `technical_unresolved`·`human_needed` → `human_review`. 같은 상태로의 재판정도 batch에 연결된 이벤트로 남긴다.
  - 사람 `decisions`는 만들지 않는다. `keep_direction_wrong`은 격리본을 선호해야 하고 근거 SHA가 필요하다.
- **입력 형식**: `{"kind": "quarantine_assessments", "inventory_sha256": ..., "assessments": [{"operation_id", "verdict", "reason", "keep_file_id", "discard_raw_sha256", "keep_raw_sha256", "read_ranges": [{"chars": N}], "evidence_path"?, "evidence_sha256"?, "preferred_file_id"?}]}`. ID와 SHA는 `queue`의 inventory에서 옮긴다.
- **재사용**: `queue`는 같은 operation의 비-legacy 판정 중 discard·현재 keep file, 양쪽 raw SHA, 정책 주 버전이 같은 것을 찾으면 `assessed`로 분류하고 다시 읽지 않는다. 판정이 있으나 맞지 않으면 `assessment_stale`이다.
- **`plan --batch ID [--include-cleared]`** (읽기 전용): 완료되지 않은 batch만 받는다(`quarantine_cleanup`, 그리고 3단계로 미룬 격리를 판정한 `periodic_sweep`; 후자는 `sweep-plan`이 이 계획을 품는다). 최신 이벤트가 이 batch인 미처분 item(옵션으로 batch 밖의 `cleared`도)을 다시 해시해 목록을 만든다. `cleared` → 영구 삭제, `restore_planned` → 판정에 따라 교체(preferred copy) 또는 복원과 관계(`same_work_distinct_variant`·`distinct_work`), `hold_merge` → 합본 보류, `human_review` → 사람 검토. 이 batch에서 복원은 끝났지만 밀려난 보관본 격리가 남은 교체는 `resume_replace`(실행 대상)로 다시 나온다. 계획은 `assess --compute`와 같은 메모리 copy selection으로 근거를 다시 만들므로, 그 계산으로 자동 정리된 항목이 계획에서 stale이 되지 않는다.
  - 차단:
    - 차단 사유, `execution_notes`(device drift), 판정의 file·SHA·keep·정책 불일치
    - 패치 이후 사람 관계가 걸린 항목(`human_relation_conflict`·`human_relation_linked`; 영구 삭제·복원·교체 모두). 같은 쌍의 `same_content`는 격리와 일치하므로 영구 삭제를 막지 않는다. 대신 복원·교체는 `human_same_content`로 막고, `assess`는 복원·교체 판정(`both_preserve_variant`·`distinct_work`·`keep_direction_wrong`)을 거부한다.
    - AI 판정 없이 `queue:auto_clear`로 정리됐지만 지금은 `auto_clear`가 아닌 항목(`auto_clear_stale`). 판정 없는 `cleared`는 이전 AI 보류(`prior_ai_hold`)도 막는다. 단 패치 이후 사람 폐기(`human_decision`)는 옛 AI 보류보다 우선한다.
    - 다른 미처분 격리가 아직 keep으로 쓰는 파일의 삭제(`keep_of_unresolved`). 그 격리가 차단·보류이든 같은 계획의 삭제 대상이든 막으며, 연쇄는 바깥 항목이 처분된 다음 회차에 정리된다.
    - 같은 keep을 두 번 교체(`keep_replaced_twice`), 같은 계획의 교체가 옮기는 keep에 기대는 항목(`keep_replaced_in_plan`), 복원 목적지 공유·점유(끊긴 symlink 포함)
    - `restore_planned`인데 판정이 없거나 알 수 없는 판정
  - 관리형 미리보기: 남은 항목마다 실제 실행 경로의 읽기 전용 미리보기(`purge_preview`·`restore_preview`·`preferred_copy_preview`)를 돌려, 그 경로가 거부할 항목을 `preview:` 사유로 미리 차단한다. 예를 들어 기록 keep이 비활성인 계보 1단계 이상의 `user_quarantine` 삭제, 보호·대표·판본 파일의 교체가 여기서 걸린다. 복원은 미리보기의 격리본 SHA와 현재 keep 바이트 SHA를 다시 대조한다. 미리보기의 `plan_sha256`은 항목에 `preview_sha256`으로 고정된다.
  - 복원 목적지는 원래 house 경로가 비어 있으면 그곳, 아니면 keep 폴더에 원래 파일명으로 둔다.
  - `user_approved_discard` 폴더 근거만으로 `cleared`이고 AI 판정이 없는 항목은 `awaiting_ai`로만 나열한다(결정 사항 5, 2026-12-04 전에는 `sweep_deferred`). 실행 대상이 아니다.
  - 실행 대상(purge·restore·replace)의 canonical SHA가 `plan_sha256`, 개수가 `action_count`다.
- **`apply --plan FILE --confirm-count N --confirm-plan-sha256 SHA`**: 파일 내용 SHA, 확인 수와 SHA, 현재 DB·파일로 다시 만든 계획의 SHA가 모두 같아야 시작한다. 하나라도 다르면 아무것도 바꾸지 않는다. 순서는 교체 → 복원 → 영구 삭제이며 각 항목은 기존 관리형 경로가 자체 Doctor·backup·actual run·journal로 처리한다.
  - 재검증: 각 관리형 경로는 자기 root lock을 잡은 직후, 변경 전에 `revalidate` 콜백으로 새 계획을 만든다. 실행할 항목이 같은 SHA·keep·판정·`preview_sha256`으로 그대로 있어야 하고, 아니면 아무것도 바꾸지 않고 멈춘다. 완료된 batch의 계획은 실행하지 않는다.
  - 교체 재개: `resume_replace`는 같은 operation의 가장 최근 교체 의도만 본다. 그 의도에 묶인 복원 operation이 실제로 commit됐고 밀려난 보관본이 아직 격리되지 않았을 때만 나온다. 수동 복원 등 다른 복원은 해당하지 않는다. 계획은 두 사본의 디스크 identity·바이트, 보호·대표·판본, 패치 이후 사람 관계를 다시 확인하고, 같은 keep을 겨냥한 다른 교체를 막는다. `library_management.complete_preferred_copy`는 같은 검사를 거쳐 기존 `user_quarantine`으로 밀려난 보관본을 보존한다.
  - 교체: `library_management.apply_preferred_copy`(기존 `preferred_copy_preview`·`_restore_quarantine_file`·`user_quarantine`의 조합)를 부른다. 교체 의도(`quarantine_intents`, kind `replacement`)는 root lock·미리보기·재검증·Doctor를 통과한 뒤, 복원 operation을 만드는 transaction에서 그 operation ID와 함께 기록된다. 첫 이동 전에 실패하면 의도가 남지 않는다. 밀려난 보관본의 승인 상태도 격리 operation 생성과 같은 transaction에서 의도로 남기므로, 복구 경로가 commit을 재개해도 `cleared`·`user_approval`·batch가 유지된다. 밀려난 보관본은 `trash_bin/replaced_after_ai_audit`에 보존된다. 그 item은 격리 commit과 같은 transaction에서 바로 `cleared`(`actor=user_approval`, 이 batch)로 생기고, 방향이 반대인 원래 판정을 붙이지 않는다. 관계 decision은 만들지 않는다.
  - 복원: `apply_restore(approval=...)`. decision `evidence_json`에 `actor=user_approval`, `assessment_id`, `batch_id`, `cleanup_plan_sha256`을 남긴다. 활성 distinct/variant 관계는 1단계 auditor의 `active_distinct_decision_for_pair` 검사로 같은 쌍의 자동 격리를 막는다.
  - 영구 삭제: `purge_preview`/`apply_purge`(200개 단위). 계획이 청크별 미리보기 SHA(`purge_preview_sha256`)를 고정하고, 실행 직전 미리보기가 같아야 한다.
  - **승인 항목과 계보 재검증(2026-12-01 네온 리뷰)**: `user_approval:sweep:`·`user_approval:merge:`·`user_approval:replaced_by_preferred_copy`로 정리된 항목은 사용자가 batch 승인한 처분이다. 계보가 그대로(keep이 활성)이면 `approved_cleared`로 분류돼 다시 읽지 않고, 판정 없는 `cleared`에 걸리는 `prior_ai_hold`도 적용하지 않는다. 단 자동 쌍(`:auto_one_copy`)으로 정리됐는데 지금 `discard_unique_material`이면 막는다. keep이 뒤에 다시 격리돼 계보가 이어진 항목은 그 근거(현재 바이트의 판정, 사람 폐기, 합본 승인)가 있으면 `revalidate_purge`로 현재 keep에 다시 묶은 뒤(`user_approved_purge_revalidation`, group `stage2_lineage_revalidation`) 같은 실행에서 영구 삭제하고, 근거가 없으면 `lineage_needs_verdict`로 막아 AI 판정을 받게 한다. 재검증은 200개 단위로 묶어 실행한다.
  - 사후 상태: 관리형 단계가 `needs_review`를 돌려주거나 최종 Doctor·index 갱신이 실패하면 batch 결과는 `needs_review`이고 문제 목록을 남긴다.
  - 중간 실패는 그 지점에서 멈추고 실패 요약을 반환하며 batch는 열어 둔다. 성공하면 batch를 닫고 결과(대상 수, 자동 정리 수, AI가 읽은 쌍·문자 수, 오탐 수, 보류·차단 수)를 `result_json`에 남긴다.
- **2026-11-29 운영 DB 사본 dry run**(파일 무변경): 빈 판정 batch로 `assess` → 자동 정리 5건. `plan --include-cleared` → 영구 삭제 28건(약 111MB; `user_approved_discard` 폴더 근거 23건, 기계 근거 5건), 차단 2건(두 건 모두 device drift와 사람 관계 충돌). 폴더 근거 23건은 `cleared`지만 결정 사항 5에 따라 3단계 sweep 판정 전까지 영구 삭제하지 않는다. 같은 사본에서 다시 만든 계획: 영구 삭제 5건(약 32MB, 기계 근거), `sweep_deferred` 23건, 차단 2건(위와 같은 두 건).

### 구현된 `queue`·`packet`의 세부 규칙

- **읽기 전용.** DB는 `mode=ro`와 `PRAGMA query_only`로 연다(TEMP 쓰기도 거부). WAL reader는 `-shm`의 read mark만 갱신하며 DB 파일·`-wal`은 바꾸지 않고 checkpoint하지 않는다. 장시간 작업은 SQLite backup API 사본을 쓴다. 파일은 읽기만 하고 `--output`은 새 파일에만 쓴다(덮어쓰기 거부).
- **한 번 읽기.** `operations`의 격리·자식 행을 한 번 읽어 메모리에서 처분 여부와 계보를 계산한다. schema 19에는 계보 인덱스가 없다.
- **계보.** keep이 비활성이면 그 파일의 최신 미복원 격리 operation의 `keep_file_id`를 따라 활성 house 파일까지 간다(최대 16단계). 끊김·순환은 `blocked`.
- **근거 선택.** 후보는 schema 20의 commit 시점 근거 행, 기록 keep(계보가 있으면 현재 keep도)과의 `review_items` 모든 행, 격리 시각 이전 `pair_cache` 행이다.
  - 기록에 raw SHA 쌍이 있으면 현재 (discard, keep) 바이트와 어느 방향으로든 정확히 같아야 하고, 다르면 다른 바이트의 기록으로 보고 버린다. SHA가 없으면 기록의 fingerprint 쌍이 operation의 fingerprint와 같을 때만 확인된 것으로 친다. 확인되지 않은 근거는 정규화 동일이어도 `evidence_side_unverified`다.
  - `copy_selection_revalidated`는 기록 당시의 (source, keep) file ID·SHA로 방향을 정하고, 지금 쌍과 맞지 않으면 쓰지 않는다.
  - 순위: 확인된 근거 → 유효한 copy selection(진단 아님, 비교 완료) → 양방향 → 단방향 → commit 근거 → 기록 keep 순이다. 뒤에 생긴 사람·복원 review 행이나 실패한 진단이 기계 근거를 가리지 않는다.
- **`auto_clear`.** exact는 현재 keep과 raw SHA가 다시 같을 때(계보 깊이 무관). 본문 격리는 다음을 모두 만족해야 한다.
  - 계보 0단계, keep 미변경
  - 양방향 모두 `text_preview`의 ordered-body 동일성 규칙 충족: 95% 이상, 길이 정보가 있으면 최소 원문 길이와 최대 불일치 상한까지. 정규화 SHA 동일도 인정한다.
  - 확인된 copy selection `policy_default`·`prefer_copy`(keep 쪽)·정규화 동일. `copy_selection_diagnostic`(동일성 미확립)과 `status`가 `compared`가 아닌 결과(`character_refinement_only` 등)는 근거가 아니다(`copy_selection_diagnostic_only`·`copy_selection_uncompared`).
  - 사람 관계·판본 불일치·보류 없음
  - 재사용은 그 operation의 가장 최근 AI 판정 하나만 본다. 더 오래된 판정이 다시 맞아도 되살리지 않는다.
- **폴더 승인 backfill.** 패치 이전 `user_approved_discard` 폴더 근거로 `cleared`이고 AI 판정이 없는 항목은 2단계 `queue`에서 `needs_ai`(`approved_folder_backfill`)로 분류된다(결정 사항 5의 2026-12-04 변경. 전에는 `sweep_deferred`로 3단계에 미뤘다).
- **`human_decided`.** 패치 이후 사람이 폐기한 격리(웹 관리 폐기 `user_approved_discard`, 검토함 삭제 `user_discard_quarantine`, `human_quarantine`, keep 없는 폐기)는 `cleared`(`human_decision`)로 생기고, AI가 읽지 않으며 `assess`가 판정을 거부한다. 계획에서는 판정 없이 영구 삭제 대상이다(결정 사항 6).
- **관계 우선순위.** 패치 이후 사람 decision(`settings.quarantine_pipeline_cutoff`의 decision ID 초과이고 `actor=user_approval`이 아닌 것)은 `human_relation_conflict`·`human_relation_linked`로 막는다. 같은 쌍의 패치 이후 사람 `same_content`는 한 사본 유지(`one_copy_ok`)만 허용한다. 패치 이전 decision과 파이프라인 batch 승인으로 생긴 decision은 `legacy_relation`으로 AI 판정 대상이다. 판본 불일치(`variant_mismatch`)도 AI가 판단하며, 계획에서 단독으로 막지 않는다.
- **보류는 자동 정리하지 않음.** `AI_followup_originals` 폴더(`hold_merge`)와 현재 SHA가 같은 이전 AI 의견 `preserve`·`ai_followup`·`human`은 `needs_ai`에 남는다.
- **device drift.** inode·size·mtime이 같고 `st_dev`만 다르면, 기록된 raw SHA(operation 또는 fingerprint)와 현재 바이트가 같을 때만 차단하지 않고 `execution_notes`에 `*_device_drift`를 남긴다. 대조할 기록 SHA가 없으면 `identity_changed`로 차단한다. 관리형 실행 전에 원버튼 device rebind가 필요하다. `--no-hash`에서는 내용 교체와 구별할 수 없으므로 `blocked`.
- **`--compute`.** 근거가 없거나 단방향뿐인 계보 0단계 TXT 쌍은 현재 SHA를 확인한 바이트로 `assess_copy_pair`를 메모리에서 실행해 근거를 대신한다. DB에 기록하지 않는다. 다른 이유(관계·보류·계보)가 있으면 실행하지 않는다.
- **`packet` 발췌.** 기록된 차이 구간은 그 근거가 현재 keep에 대한 것일 때(계보 0단계 또는 현재 keep 근거)만 쓴다. 계보가 이동했으면 `--compute`로 현재 keep과 다시 계산한다. 계산은 queue가 해시한 identity와 같은 파일을 읽었을 때만 쓴다. 이렇게 얻은 copy_selection 차이 구간을 정규화 좌표에서 원문 줄 번호로 역매핑하고, 앞뒤 문맥·직전 회차 제목·대응 구간을 문자 상한(구간 2,000자, 전체 40,000자) 안에서 낸다. 구간 내용 SHA를 다시 계산해 `content_sha256_verified`로 대조한다. TXT 쌍만 지원하고 EPUB은 `ai_review_tools.py`로 넘긴다.
- **inventory.** 대상 operation ID, discard·현재 keep file ID와 raw SHA를 정렬해 `inventory_sha256`으로 고정한다. 이후 `plan`·`apply`가 이 값으로 재대조한다.


## 이전 계획

1. schema 20 migrator가 테이블과 인덱스를 만든다. 기존 [변환 절차](../operations/state-maintenance.md#schema-변환과-rollback)처럼 gate·backup·rollback을 따른다.
2. 모든 committed 격리 operation에 `quarantine_items`를 만든다. 상태는 자식 operation(purge·restore)과 현재 폴더에서 유도한다(`user_approved_discard`는 승인 대기, `AI_followup_originals`는 `hold_merge`, 그 밖은 `pending_ai`).
3. 처분되지 않은 항목만 `quarantine_evidence`를 `review_items`·`pair_cache`에서 채운다(`completeness=backfilled`/`missing`). 이미 영구 삭제된 항목은 근거를 채우지 않는다.
4. 기존 `ai_review_assessment` 308쌍을 `ai_assessments`로 복사한다. 감사 JSON의 판정은 `import` 보조 명령으로 현재 SHA가 같은 것만 가져온다.
5. writer 변경(구현): `decision_store.transition_operation(..., "committed")`이 같은 transaction에서 `quarantine_pipeline.on_operation_committed`를 부른다. 모든 격리 writer와 중단 뒤 재개(db_done → committed)가 같은 경로를 지나므로 근거·item 없이 격리가 commit될 수 없다. 폴더 격리 재개의 일괄 SQL commit도 operation마다 같은 전이로 바꿨다.
   - **격리 commit**: `quarantine_evidence` 1행과 `quarantine_items`·최초 이벤트(`actor=writer`). 근거 출처는 호출자가 넘긴 commit 시점 증명(`user_quarantine(quarantine_evidence=...)`, ordered-body 자동 격리는 pinned descriptor의 copy_selection·양방향 coverage·좌표·`PAIR_POLICY_VERSION`)이면 `commit`(완결도는 양방향+copy_selection이면 `full`, 아니면 `one_direction`), exact는 journal의 원본 SHA와 keep fingerprint SHA가 같으면 `commit`/`full`, 그 밖에는 같은 쌍의 review·pair cache 기록에서 유도해 `backfilled`(기계 기록 없음은 `missing`)다.
   - **최초 상태**: writer(패치 이후)는 사람 폐기 폴더·`human_quarantine`·keep 없는 폐기를 `cleared`(`human_decision`)로, 그 밖은 `AI_followup_originals` → `hold_merge`, 나머지 `pending_ai`로 둔다. backfill(패치 이전)은 `user_approved_discard` → `cleared`(폴더 근거, sweep 대기), `AI_followup_originals` → `hold_merge`, purge 재검증 → `cleared`, 계보 단절 → `blocked`, keep 없는 폐기 → `cleared`, 그 밖 `pending_ai`이다(`initial_state`).
   - **keep 계보 projection**: keep이었던 파일이 격리되면 그 파일을 `current_keep_file_id`로 가진 미처분 item이 새 keep을 가리키게 한다. 정확한 계보는 `queue`가 journal에서 다시 계산한다.
   - **자식 operation commit**: `quarantine_purge` → `purged`, `user_quarantine_restore` → `restored`, `user_approved_purge_revalidation` → `cleared`(이벤트에 자식 operation ID). `preferred_copy` 교체는 기존 격리의 restore와 옛 보관본의 새 격리로 기록되므로 두 규칙으로 처리된다. item이 없는 격리의 자식 commit은 실패한다(fail-closed).

## 결정 사항 (2026-11-29 확정)

1. **AI 판정 기록의 무게.** 파일을 바꾸지 않는 append-only 기록(`assess`)은 actual run 없이 root lock 아래 batch당 DB backup 1회로 허용한다. 활성 actual run을 요구하면 판정이 다시 DB 밖으로 나간다.
2. **복원 관계의 실행 주체.** 관계는 `apply`가 복원과 같은 실행에서 만든다. 사용자는 항목별로 판정하지 않고 batch의 수량·plan SHA를 1회 확인한다. `decisions.evidence_json`에 `actor=user_approval`(batch 단위 승인), `assessment_id`, `batch_id`를 남긴다. `assess` 단계에서 AI가 관계를 바로 만들지 않는다. 파일이 아직 격리 중이라 효과가 없고, 틀린 판정이 사람 확인 없이 남기 때문이다. 2026-11 AI 복원 17건에는 해당 쌍의 활성 관계가 없다. 교체형 복원이면 정상이지만, 둘 다 보존한 경우라면 다음 1단계에서 다시 격리될 수 있다.
3. **2단계 증분 회수의 기본값.** 켠다. 범위는 watermark 이후 입고 파일로 제한한다.
4. **DB 전체 snapshot 대체.** inventory 고정과 실행 직전 재대조로 대체하고, 장시간 기계 비교가 필요할 때만 snapshot을 만든다.
5. **`user_approved_discard` 폴더의 처리 (2026-11-29 추가 확정).** 이 폴더의 미처분 격리는 사용자가 이미 폐기를 승인한 것으로 보고 `cleared`로 둔다. 2단계에서는 AI가 읽지 않지만 영구 삭제하지도 않는다. `plan`은 AI 판정이 없는 이런 항목을 `sweep_deferred`로 따로 나열하고, 3단계 정기 sweep이 이 항목을 판정 대상에 넣어 AI가 읽는다. 그 판정(`one_copy_ok`)이 기록된 뒤에야 영구 삭제 목록에 오르며, 이때도 batch의 수량·plan SHA 확인과 `purge_preview`의 keep 안전 재검증을 거친다. 이 규칙은 패치 이전(backfill) 항목에만 적용된다. 패치 이후 같은 폴더에 생긴 격리는 사람 결정이다(결정 사항 6). **2026-12-04 변경:** 3단계가 보류 강등으로 바뀌어(2026-12-03 사용자 결정) 이 항목은 2단계 AI가 읽는다. AI 판정이 기록될 때까지 영구 삭제하지 않는 규칙은 그대로이며 `plan`은 이를 `awaiting_ai`로 나열한다.
6. **사람 판단의 우선순위 (2026-11-30 확정).** 목표는 1·2단계를 거치면 사람의 개입 없이 정리가 끝나고, 3단계가 AI 판단을 번복하더라도 결과가 더 명확해지는 것이다.
   - 패치(schema 20 변환) 이전의 사람 판단(`same_content` 등 decision, 폴더 승인)은 상당수가 AI 판단이 사람 판단으로 기록된 것이므로 우선하지 않는다. AI가 같은 기준으로 다시 판단해 격리하거나 살리며, 그 복원·관계 교체(`apply_decision`이 같은 쌍의 이전 decision을 supersede)도 batch 승인에 포함된다.
   - 패치 이후의 사람 판단은 우선한다. 사람 decision이 걸린 항목은 영구 삭제·복원·교체에서 막히고, `assess`도 그 항목의 AI 판정을 받지 않는다. 같은 쌍의 `same_content`는 격리와 일치하므로 막지 않는다. 사람이 폐기한 격리는 AI가 다시 판단하지 않으며, 옛 AI 보류보다 우선한다.
   - 경계는 변환 시점의 최대 decision·operation ID(`settings.quarantine_pipeline_cutoff`)다. 파이프라인 `apply`가 만든 decision(`actor=user_approval`)은 AI 판단의 승인으로 보고, 이후 AI 판정으로 번복될 수 있다.

## 인수 기준

추가(2026-11-30): 교체가 두 이동 사이에서 중단돼도 다음 계획이 마무리한다. 재개된 commit도 승인된 최초 상태를 유지한다. commit 뒤 journal 기록 전 중단 후 19로 복원해도 rollback backup이 남는다. schema 19 구조 결함은 commit 전에 거부된다. 패치 이후 사람 폐기는 AI 없이 정리되고 AI가 번복하지 못한다. 회귀는 `test_quarantine_cleanup.py`, `test_quarantine_pipeline_writer.py`, `test_quarantine_pipeline_migration.py`에 있다.


- 격리 commit이 근거 행 없이 끝날 수 없다(중단·재개 포함).
- `queue`와 `packet`은 DB와 파일을 바꾸지 않는다. SHA가 바뀐 항목은 `blocked`가 된다.
- 같은 SHA·정책의 판정은 재사용되고, 한쪽 SHA가 바뀌면 재사용되지 않는다.
- `apply`는 plan SHA·수량 불일치 때 아무것도 바꾸지 않고, 모든 파일 변경이 기존 journal로 남는다.
- 복원된 "둘 다 보존" 쌍은 다음 1단계 실행에서 다시 격리되지 않는다.
- migrator backfill 결과의 항목 수가 committed 격리 operation 수와 같다.
- batch 보고에 대상 수, 자동 정리 수, AI가 읽은 쌍·문자 수, 오탐 수를 남겨 비용을 측정한다.
