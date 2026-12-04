# AI 직접 검토 운영

이 절차는 입고 후 중복·보관본·제목 오표제를 AI가 직접 검토할 때 반복해서 사용한다. 판정과 보호의 상세 기준은 [중복 판정 사양](../SPEC/duplicate-policy.md), 실제 복원·교체·합본 반영·영구 삭제는 [검토 운영](review.md)을 따른다. 실행 환경과 경로 설정은 [개발 설정](../development/setup.md)을 확인한다.

## 운영 주기

중복 정리는 세 단계로 나눈다(2026-12-03 사용자 결정). 1단계는 기계 판정, 2단계는 사용자가 부른 AI의 처분 판정, 3단계는 서재 전체의 재검사다. 격리와 보류는 모두 2단계에서 AI가 본다. 사람은 AI가 판정할 수 없다고 넘긴 항목만 확인한다. 서재 파일끼리의 관계는 파일이 바뀌지 않으면 그대로이므로, 유효한 이전 판정이 있는 쌍을 매번 다시 읽지 않는다.

| 단계 | 주기·주체 | 범위 | 결과 |
| --- | --- | --- | --- |
| 1. 입고 점검 | 새 도서마다, 원버튼(기계) | 신규 입력 × 서재 | raw 동일은 삭제(exact 격리 뒤 2단계 자동 영구 삭제), [판정 기준](../SPEC/duplicate-policy.md)을 통과한 본문 중복은 불완전한 판본 격리, 그 밖은 입고. 기계가 정할 수 없는 관계는 보류(입고 대기·warning·열린 검토 관계)한다. 양쪽에 상대에게 없는 본문이 있는 신규 사본(합본·사본 선택 AI 검토)도 temp에 두지 않고 warning으로 보류한다. |
| 2. 격리·보류 정리 | 사용자가 AI를 부를 때 | 처분되지 않은 격리 operation 전체와 열린 검토 관계(보류) | 기계 분류 뒤 필요한 것만 AI가 읽는다. 판정 목록을 한 번 승인받아 영구 삭제·입고(복원·채택)·관계 기록으로 처리한다. AI가 정말 판정할 수 없는 것만 사람 확인으로 넘긴다. 격리는 [격리 정리 절차](#격리-정리-절차-2단계), 보류는 [열린 검토 정리](#열린-검토-정리-2단계)를 따른다. |
| 3. 정기 sweep | 비정기. 탐지 규칙·정책 버전이 바뀌었을 때나 긴 간격으로 | 입고된 서재 전체 | 1단계가 후보로 만들지 않은 관계(제목 독립·다른 core·과거 정책)를 찾아 중복 후보를 열린 검토 관계(보류)로 강등하고 2단계로 넘긴다(`sweep-hold`). 파일은 옮기지 않는다. |

3단계는 판정·처분하지 않는다. `sweep`이 만든 후보 중 처리할 것이 남은 쌍(`needs_ai`·`auto_one_copy`·`approved_pending`·`pending_followup`)을 `sweep-hold`가 서재 파일끼리의 열린 관계(`sweep_candidate`)로 연다. 그 뒤는 [열린 검토 정리](#열린-검토-정리-2단계)와 같다. 이전 AI 판정이 있는 쌍은 그 판정을 관계 근거(`prior_verdict`)로 넘긴다. 이미 열린 관계가 있거나 sweep 뒤 바뀐 파일은 건너뛴다. 예전 3단계 실행 경로(`sweep-assess`·`sweep-plan`·`sweep-apply`)는 남아 있지만 표준 절차가 아니다. 아래 절차를 자동화할 큐·근거·판정 기록 도구와 DB 관계는 [격리 정리 파이프라인 재설계](../design/quarantine-review-pipeline.md)에 있다. `queue`·`packet`·`assess`·`plan`·`apply`가 구현됐다. 판정 기록 이후 명령은 운영 DB가 schema 20으로 변환된 뒤에 쓰고, 변환 전에는 `queue`·`packet`만 쓴다. 3단계 후보 inventory(`sweep`), 쌍 packet(`pair-packet`), 판정 기록·계획·실행(`sweep-assess`·`sweep-plan`·`sweep-apply`), 합본(`merge-build`·`merge-plan`·`merge-apply`)과 2단계 증분 회수(`sweep --recall`)가 구현됐다. 내용 지도 cache가 먼저 채워져 있어야 하고, 증분 회수는 현재 탐지 정책의 전체 sweep이 한 번 끝난 뒤에 쓴다([3단계 설계](../design/stage3-sweep.md)). 외부 리뷰(GPT Pro·네온)를 반영했고, 2026-12-01부터 운영 DB에서 실행하고 있다(실행 결과는 [TODO](../TODO.md)).

```bash
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py --db <snapshot.sqlite3> queue --compute --output <비공개 경로>/queue.json
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py --db <snapshot.sqlite3> packet --op <operation_id> --compute --output <비공개 경로>/packet.json
PYTHONPATH=backend .venv/bin/python backend/content_map.py coverage
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py --db <snapshot.sqlite3> sweep --output <비공개 경로>/sweep.json
# 3단계 보류 강등: 운영 DB에 열린 관계만 쓴다(Doctor·backup, 파일 무변경). --dry-run은 읽기 전용
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py sweep-hold --report <비공개 경로>/sweep.json --dry-run
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py --db <snapshot.sqlite3> pair-packet --left <file_id> --right <file_id> --output <비공개 경로>/pair.json
```

```bash
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py assess --batch <비공개 경로>/assessments.json --compute
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py plan --batch <batch_id> --output <비공개 경로>/plan.json
# 문서화된 절차의 계획은 묻지 않고 실행해 수량·용량·결과를 보고한다(ai-review-tools.md 공통 규칙)
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py apply --plan <비공개 경로>/plan.json --confirm-count <N> --confirm-plan-sha256 <SHA>
# 3단계(sweep batch)
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py sweep-assess --batch <비공개 경로>/sweep_assessments.json
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py sweep-plan --batch <batch_id> --output <비공개 경로>/sweep_plan.json
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py sweep-apply --plan <비공개 경로>/sweep_plan.json --confirm-count <N> --confirm-plan-sha256 <SHA>
# 합본(상보적 누락)
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py merge-build --manifest <비공개 경로>/merge_manifest.json --output-dir <비공개 0700 경로>
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py merge-plan --build <build.json> --review <join_review.json> --output <비공개 경로>/merge_plan.json
PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py merge-apply --plan <merge_plan.json> --build <build.json> --review <join_review.json> --confirm-count <N> --confirm-plan-sha256 <SHA>
```

명령별 쓰기 범위: `queue`·`packet`·`sweep`·`pair-packet`·`plan`·`sweep-plan`·`merge-plan`은 읽기 전용이다(`merge-build`는 지정한 비공개 디렉터리에 후보와 보고만 새로 쓴다)(`mode=ro`·`query_only`). 서버가 떠 있어도 DB 파일과 `-wal`을 바꾸지 않지만 긴 작업은 backup API 사본을 쓴다. `assess`·`sweep-assess`·`sweep-hold`는 DB에만 쓴다(root lock, 실행당 backup 1회). `apply`·`sweep-apply`·`merge-apply`는 관리형 경로를 통해 파일과 DB를 바꾼다. `--db`를 생략하면 운영 DB를 대상으로 한다. 출력에는 개인 경로·본문 발췌가 있으므로 비공개 감사 영역에만 저장한다. 분류·발췌 규칙은 [재설계의 구현 세부](../design/quarantine-review-pipeline.md#구현된-queuepacket의-세부-규칙)를 따른다.

## 격리 정리 절차 (2단계)

1. **사전 확인.** 진행 중 입고, Doctor, 미완료 operation/group, 승인·활성 actual run이 모두 없어야 한다. 문제가 있으면 정리를 시작하지 않고 상태부터 보고한다.
2. **대상 고정.** committed `user_quarantine`·`exact_quarantine`·`human_quarantine` 중 처분되지 않은 것이 대상이다. schema 20에서는 `quarantine_items`의 상태가 `purged`·`restored`가 아닌 것이다. 각 대상의 operation ID, 격리 경로와 현재 identity·SHA, keep과 현재 활성 keep까지의 계보를 inventory로 고정한다(`queue`의 `inventory_sha256`). 운영 DB 전체 사본은 장시간 기계 비교가 필요할 때만 만든다.
3. **읽기 전 분류.** 파일 본문을 AI가 읽기 전에 기록만으로 나눈다(`queue`의 `auto_clear`·`needs_ai`·`blocked`와 `reasons`).
   - AI 판정 뒤 영구 삭제: schema 20 이전 `user_approved_discard` 폴더 격리(backfill, 2026-12-03 기준 22건). `queue`는 `needs_ai`(`approved_folder_backfill`)로 나열하고, `plan`은 AI 판정이 기록될 때까지 영구 삭제하지 않고 `awaiting_ai`로 따로 보인다(2026-12-04 변경, 이전에는 3단계로 미뤘다). 그 뒤 검토 처리함 `delete`로 들어온 격리는 사람 결정으로 바로 영구 삭제 대상이다.
   - 바로 정리 가능: exact이고 현재 keep이 활성이며 양쪽 raw SHA가 다시 같다. 또는 본문 격리이고 양방향 근거와 현행 사본 선택 결과가 `policy_default`·`prefer_copy`이며 keep 활성, 보호·대표·판본·사람 관계와 충돌이 없다. 이전 사본 선택 정책으로만 확보한 기계 근거는 `--compute`로 현재 양쪽 파일을 재검증하거나 AI가 확인한다.
   - AI 확인: copy_selection `ai_review`·`ai_review_merge`, 근거가 단방향뿐이거나 없음(과거 정책 격리), keep이 교체돼 계보가 1단계 이상, 보호·대표·판본·사람 관계와 연결, 이전 AI 판정이 없거나 SHA가 바뀜.
   - 보류: 파일 누락, identity 변경, 계보 단절, 읽기 실패. 이유를 남기고 처분하지 않는다.
4. **AI 확인.** `packet`이 낸 차이 구간과 앞뒤 문맥, 회차 경계, 시작·끝을 먼저 읽는다. 현재 격리본과 keep 양쪽 SHA가 기록과 일치할 때 과거 차이 좌표를 사용한다. SHA가 다르면 `packet --compute`로 현재 차이 구간을 다시 계산한다. 필요할 때만 [후보와 직접 읽기](#후보와-직접-읽기)의 기준으로 범위를 넓힌다.
5. **판정 기록.** 판정마다 양쪽 file ID, 현재 raw SHA, 읽은 구간, 근거 파일 SHA를 남긴다(`assess`). 같은 SHA의 유효한 판정은 다음 정리에서 다시 읽지 않는다(`queue`의 `assessed`).
6. **실행 목록과 승인.** 영구 삭제·교체·복원·합본 보류·사람 검토 목록과 수량·용량을 계획으로 고정하고(`plan`), 그 수량·plan SHA로만 실행한다(`apply`). 문서화된 절차의 계획은 묻지 않고 실행해 보고한다([AI 작업 도구](ai-review-tools.md#공통-규칙)). 예상 밖의 계획만 사용자에게 보인다.
7. **실행.** 영구 삭제는 [웹 관리의 선택 삭제](review.md#웹-관리-선택-대상과-계획-확인), 교체는 [보관본 교체](review.md#검토한-같은-작품의-보관본-교체), 복원은 [관리형 복원](review.md#복원), 합본은 [합본 반영](review.md#검증한-합본의-서재-반영)을 따른다. 배치 복원은 승인한 keep SHA를 원본 소비 직전까지 검증한다. 끊어진 심볼릭 링크도 원래 경로의 점유로 처리한다.
8. **완료 확인.** 파일·journal, Doctor, 미완료 작업, 프로젝트·house·확장 index를 확인하고 대상 수, 바로 정리한 수, AI가 읽은 쌍 수, 오탐 수, 보류 수를 따로 보고한다. `replacement_resume_pending`이면 배치가 열려 있다. 차단 원인을 해소한 뒤 같은 배치의 계획을 다시 만들고 승인한다. sweep에 포함된 교체도 재개되기 전까지 배치와 watermark를 그대로 두며 결과의 `watermarks`는 빈 목록이다.

### DB에서 확인할 위치

`queue`·`packet`이 아래를 모아 준다. 직접 볼 때의 위치다.

| 확인 항목 | schema 20 | schema 19(변환 전) |
| --- | --- | --- |
| 격리 사실·대상·keep·SHA | `operations`의 `file_id`, `keep_file_id`, `expected_fingerprint_id`, `expected_keep_fingerprint_id`, `source_sha256`, `quarantine_path` | 같음 |
| 처리 상태 | `quarantine_items.state`와 `quarantine_item_events`(이벤트마다 batch·actor·자식 operation). 폴더명은 물리 배치일 뿐이다. | 자식 operation(`quarantine_purge`·`user_approved_purge_revalidation`·`user_quarantine_restore`) 유무와 `trash_bin/` 폴더명 |
| 판정 근거 | `quarantine_evidence`(격리 commit 시점, 불변)와 같은 쌍의 `review_items`·`pair_cache`. 현재 바이트에 묶인 기록만 쓴다. | 같은 쌍의 `review_items.evidence_json`, 격리 시각 이전 `pair_cache`. 정책 버전 기록 없음 |
| 계보 | keep이 비활성이면 그 파일의 격리 operation `keep_file_id`를 따라 활성 파일까지. 끊기면 보류 | 같음 |
| 보호·관계 | `files.protected`, variant·대표, `decisions`의 활성 관계. 패치 이후 사람 decision은 우선한다(결정 사항 6). | 같음(우선 규칙 없음) |
| 이전 AI 판정 | `ai_assessments`(비-legacy, 가장 최근 1건, 양쪽 SHA·현재 keep·정책 주 버전 일치 시 재사용). legacy는 `verdict=legacy_route` | `review_items.evidence_json.ai_review_assessment`와 감사 기록 |

## 열린 검토 정리 (2단계)

1단계가 보류한 관계(`review_items`의 pending·deferred)는 사람 대기가 아니라 AI 검토 대기다. 대시보드는 AI 평가가 없는 열린 관계를 `AI 검토 대기`로, AI가 사람에게 넘긴 관계(`ai_review_assessment.disposition = human`)만 `검토 사람 확인`으로 센다. 격리 정리와 같은 호출에서 처리한다.

1. **사전 확인.** 격리 정리 1단계와 같다. 직전 배치가 검토 처리함에 넣은 파일이 남아 있으면 Folderling을 먼저 한 번 실행한다(Doctor가 깨끗해야 실행된다).
2. **읽기 전 분류.** `review_evidence.py gather`로 AI 평가가 없는 열린 관계와 양쪽 파일 상태·raw SHA·저장된 review 근거를 비공개 폴더에 모으고, `review_evidence.py coverage`로 쌍마다 양방향 문장 포함률과 한쪽에만 있는 가장 긴 구간의 발췌를 만든다(후보 근거일 뿐 중복 증명이 아니다. strict 디코딩이 안 되는 TXT는 `lossy_decode`로 표시한다). 입고 대기·warning이 걸린 관계를 먼저 본다. 저장된 본문 증거(coverage·copy_selection)로 결론이 나는 것은 읽지 않는다. 제목만 같은 관계(`metadata_only`)는 본문 비교로 양쪽 다 거의 겹치지 않으면 다른 작품으로 닫는다. 이어서 `triage`가 기준 수치로 쌍을 나누고(버림 후보·합본 후보·보호·EPUB 등), `packet`이 읽을 텍스트를 만든다. 명령·수치·합본 시험(`merge-trial`·`merge-joins`)·결정 파일(`draft-batch`), 그리고 에이전트가 묻지 않고 따르는 작업 순서·멈춤 지점·열어 두는 쌍은 [AI 작업 도구](ai-review-tools.md#에이전트-작업-순서-묻지-않고-차례대로-2026-12-04-사용자-지시)에 있다.
3. **AI 판정.** 필요한 쌍만 [후보와 직접 읽기](#후보와-직접-읽기) 기준으로 읽는다. 판정마다 review ID, 양쪽 file ID와 현재 raw SHA, 사유를 남긴다.
4. **배치 작성.** 판정을 `open_review_batch` JSON으로 쓴다. 항목은 `review_id`·`action`·`reason`(과 `file_id`·`verdict`)이다. `raw_sha256`(두 파일 모두)을 생략하면 `plan --items <gather 결과>`가 gather 때 읽은 SHA로 채운다.
   - `decide`: 관계를 닫는다(`verdict`: `distinct_work`·`same_work_distinct_variant`·`same_content`, 선택 `variant_kind`). 결정 대상에 입고 대기(queue) 파일이 있으면 같은 승인 안에서 그 파일을 보류 전 위치로 되돌린다(관리형 queue 복원, 새 actual run). 결정이 그 파일을 관리 대표로 만들고 auditor는 서재·temp만 읽기 때문이다. 다음 원버튼이 이 파일을 입고하거나, 아직 결정되지 않은 다른 관계로 다시 보류한다. 같은 내용(`same_content`) 판정은 입고 대기 파일에 쓰지 않고 `discard`를 쓴다. 서재끼리 둘 다 유지도 이것으로 닫는다(파일을 옮기지 않아 동기화 폴더가 흔들리지 않는다).
   - `discard`: 버릴 파일(`file_id`)을 **영구 삭제**한다(2026-12-04부터, 전에는 처리함 `delete`로 옮기고 영구 삭제를 따로 승인했다). 관계의 다른 파일이 남길 사본이며, 그 파일이 이미 서재(house)에 있어야 한다. 남길 쪽이 아직 입고 대기·temp면 계획이 거부한다. 그 파일을 먼저 `accept`하고, 입고된 뒤 다음 배치에서 버린다. 관리 대표는 남길 파일에 대표·보호를 넘길 수 있을 때만 버린다(판본에 안 묶인 서재 파일·같은 판본 멤버·같은 작품 다른 판본의 대표, 방식과 거부 조건은 [AI 작업 도구](ai-review-tools.md#대표-인계-보호대표-파일-버림)). 그 밖의 보호 파일과 사람 판정(패치 이후, 또는 복원 흐름의 `local_user`)이 있는 쌍은 거부한다. 그 밖의 활성 둘 다 유지 판정은 항목의 `supersedes`에 적어야 뒤집으며, 그런 쌍은 별도 배치로 계획해 승인 보고에서 따로 보인다.
   - `accept`: 입고 대기·warning 파일(`file_id`)을 `txt_temp/review_actions/house/`로 옮긴다. 새 파일이 더 나으면 먼저 `accept`하고, 다음 원버튼이 입고한 뒤 다음 배치에서 기존 파일을 `discard`한다(영구 삭제의 보관본은 서재에 있어야 한다).
   - `merge`: 두 TXT 파일이 서로 빠진 가치 있는 구간을 가지면(합본 필요) 합본을 채택한다. 먼저 관계의 두 파일만으로 manifest를 쓰고(`quarantine_review.py merge-suggest --base <file_id> --donor <file_id> --output <m.json>`가 줄 diff로 빠진 덩어리만 넣은 manifest를 만든다. 교정 수준 차이는 넣지 않고 포함 판정이 교정으로 본다) `quarantine_review.py merge-build --manifest <m.json> --output-dir <비공개 0700> --house <house>`로 후보를 만든 뒤, 삽입 경계를 읽어 `merge_join_review`를 쓴다(형식은 [3단계 설계 5장](../design/stage3-sweep.md#5-합본-절차-merge)). 배치 항목은 `build`(build 보고 경로)·`join_review`(검토 경로)·`reason`이다. 기준본·채울 쪽은 서재·입고 대기(warning) 어느 쪽이든 된다. 서재 기준본이면 합본은 그 옆에, 입고 대기 기준본이면 입고 위치(서재 초성 폴더)에 `… [복구합본].txt`로 들어간다. 계획은 합본이 채택할 내용(후보 SHA·목적지·격리할 원본·남길 원본과 이유)을 고정한다. 승인한 apply가 AI의 `merge_needed` 판정을 기록하고, 다시 계산한 합본 계획이 승인 내용과 같을 때만 관리형 합본 채택(합본 입고, 포함이 증명된 원본 격리)을 실행한다. 관계의 두 파일 중 하나도 격리하지 못하는 합본은 계획이 거부한다. 보호·대표 원본은 합본에 대표를 넘길 수 있을 때 격리된다([대표 인계](ai-review-tools.md#대표-인계-보호대표-파일-버림)). 중단된 배치는 같은 계획으로 `apply`를 다시 실행해 재개한다(아래 6).
   - `human`: 사람만 정할 수 있는 관계를 사람 확인으로 넘긴다. 두 파일의 SHA와 증거 파일 SHA에 묶인 `human` 경로 AI 의견만 남기고, 판정·파일 이동은 없다. 대시보드의 `AI 검토 대기`에서 빠져 `사람 확인`으로 센다.
   - `extract`: 관계 파일(`file_id`, 활성 서재 TXT만)의 줄 단위 구간(`start`·`end`, 디코딩한 원문의 문자 위치)을 새 UTF-8 파일(`name`, 확장자 `.txt`인 이름만)로 `txt_temp/review_actions/house/`에 쓴다. 서재에 같은 바이트의 파일이 이미 있으면 계획이 거부한다. 서재 어디에도 없는 다른 작품의 글이 한 사본에 섞였을 때 원문 그대로 분리 입고하는 용도다. 정규화 500자 이상이어야 하며, 계획은 인코딩·분리 SHA·바이트 수·첫 줄과 끝 줄을 고정한다. 원본은 바꾸지 않고 관계도 열린 채로 남는다. 다음 Folderling이 분리 파일을 새 서재 파일로 입고한 뒤, 다음 배치에서 섞인 사본을 `discard`하거나 합본한다. 같은 배치에서 분리 원본을 결정·이동·버림·합본하거나 남길 사본으로 삼으면 계획이 거부한다.
   - 계획은 같은 배치에서 결정을 기록하는 파일을 옮기는 것(결정이 파일을 관리·보호·대표로 만들어 처리함이 이동을 거부한다), 한 관계의 두 파일을 모두 버리는 것, 다른 항목이 버리거나 합본하는 파일을 보관본으로 삼는 것, 합본하는 파일을 다른 항목에서 결정·이동·복원하는 것을 거부한다. 입고 대기 파일을 둘 다 유지하며 입고하려면 `decide`만 쓴다(위 복원이 따라온다).
   - AI가 판정할 수 없는 관계는 배치에 넣지 않고 `review_routing.record_ai_review_assessment`로 `human` 평가를 남긴다.
5. **계획과 승인.** `review_batch.py plan`은 읽기 전용이다. 현재 fingerprint와 실제 바이트가 판정한 SHA와 같은지, 처리함 목적지가 비었는지 확인하고 수량·계획 SHA를 낸다. 영구 삭제 목록(`purge`: 버릴 파일·남길 서재 사본)과 용량(`purge_bytes`)을 따로 낸다. 이 계획의 실행이 영구 삭제이며 되돌릴 수 없다. 문서화된 판정 기준대로 만든 계획은 묻지 않고 실행해 목록·용량을 보고한다([AI 작업 도구](ai-review-tools.md#공통-규칙)). 기준 밖의 판정이 섞이면 실행 전에 묻는다.
6. **실행.** `review_batch.py apply`는 root lock 아래 같은 계획을 다시 계산해 수량·SHA가 같을 때만 Doctor·DB backup 뒤 다음 순서로 처리한다.
   1. 결정을 기록한다. 관계 결정은 승인된 AI 판정(`actor=user_approval`)으로 기록되어 사람 결정처럼 고정되지 않고, 3단계 스윕이 다시 후보로 올릴 수 있다.
   2. 새 actual run 하나에서 결정된 입고 대기 파일을 되돌리고, 버릴 파일을 남길 서재 사본에 대해 관리형 격리한다(`trash_bin/user_discard_quarantine`, 승인 상태 `cleared`).
   3. 그 격리본을 관리형 영구 삭제로 지운다. 삭제 직전 미리보기가 격리본 custody와 보관본을 다시 확인하고, 지울 바이트와 남길 서재 사본이 승인한 SHA와 같을 때만 지운다. 어긋나면 지우지 않고 멈춘다. 남은 격리본은 승인된 격리로 남아 다음 격리 정리가 처리한다(보관본이 바뀌었으면 `blocked`, 그대로면 AI 재판정 없이 영구 삭제 대상).
   4. 합본을 채택한다.
   5. `extract` 파일을 처리함 `house`에 새로 쓴다. 원본을 승인한 인코딩으로 다시 읽어 분리 SHA가 같을 때만, temp의 `.merge_staging/`에 다 쓰고 동기화·확인한 뒤 덮어쓰지 않는 이름 변경으로 게시한다(쓰다 멈춰도 처리함에 조각이 남지 않는다). apply는 1에서 그 목적지와 승인 SHA를 DB에 남기고, 다음 Folderling은 그 바이트일 때만 새 입력으로 입고한다(바뀌었으면 멈춘다).
   6. `accept` 파일을 처리함 `house`로 옮긴다(inode를 유지하는 이름 변경). 다음 Folderling이 [실제 파일 처리함](review.md#실제-파일-처리함) 경로로 입고한다. apply는 그 파일의 file ID와 승인 SHA를 DB에 남기고, 처리함 인수는 그 파일과 SHA에만 묶는다. 승인 뒤 바뀐 파일이나 다른 파일이면 아무것도 등록하지 않고 멈춘다.
   1의 결정 기록과 같은 transaction에 승인한 계획과 진행 상태(`settings`의 `review_batch_run:<계획 SHA>`)를 남기고, 단계마다 갱신한다. 도중에 멈추면 같은 계획·확인값으로 `apply`를 다시 실행해 남은 단계만 진행한다(이미 기록한 판정 때문에 거부되지 않는다). 합본의 사후 점검이 `needs_review`면 뒤 단계를 실행하지 않고 `status: needs_review`(종료 코드 1)로 멈춘다. 끝나면 진행 기록을 지운다. 액션마다 끝난 조건(합본은 `candidate_sha256`, `accept`·`extract`는 Folderling 입고 뒤 SHA 확인)은 [AI 작업 도구](ai-review-tools.md#순서)에 있다.
   사람이 직접 처리함 `delete`에 넣은 파일은 지금처럼 다음 원버튼이 격리하고, 영구 삭제는 격리 정리 계획의 승인으로 한다. 배치 승인 범위와 섞이지 않는다.

```bash
PYTHONPATH=backend .venv/bin/python backend/review_evidence.py gather --output <비공개 경로>/items.json
PYTHONPATH=backend .venv/bin/python backend/review_evidence.py coverage --items <비공개 경로>/items.json --output <비공개 경로>/coverage.json
PYTHONPATH=backend .venv/bin/python backend/review_evidence.py triage --items <비공개 경로>/items.json --coverage <비공개 경로>/coverage.json --output <비공개 경로>/triage.json
# AI가 packet과 원문을 읽고 decisions.json을 쓴 뒤 review_evidence.py draft-batch로 review_batch.json을 만든다
PYTHONPATH=backend .venv/bin/python backend/review_batch.py plan --batch <비공개 경로>/review_batch.json --items <비공개 경로>/items.json --output <비공개 경로>/review_plan.json
# 문서화된 절차의 계획은 묻지 않고 실행해 수량·목록·결과를 보고한다
PYTHONPATH=backend .venv/bin/python backend/review_batch.py apply --plan <비공개 경로>/review_plan.json --confirm-count <N> --confirm-plan-sha256 <SHA>
```

중간 실패 시 이미 기록한 결정과 옮긴 파일은 그대로 두고, 남은 항목으로 배치를 다시 만들어 계획한다(닫힌 관계는 계획이 거부한다).

## 오탐 처리

격리가 잘못됐다고 판정한 항목은 종류에 따라 처리한다. 재격리 방지 장치가 없는 복원은 다음 1단계 실행에서 같은 쌍을 다시 격리할 수 있다.

| 판정 | 처리 | 재격리 방지 |
| --- | --- | --- |
| 보관 방향 오류(격리본이 더 온전함) | `preferred_copy`로 격리본을 복원하고 기존 보관본을 격리한다. | 한 사본만 남으므로 관계가 필요 없다. |
| 둘 다 보존(같은 작품의 실질적으로 다른 판본) | 관리형 house 복원과 `same_work_distinct_variant` 관계 | 활성 관계가 같은 쌍의 자동 격리를 막는다. |
| 서로 다른 권·범위(분권) | 관계로 두지 않고 sweep의 분권 묶음 계획(`volume_case_id`)으로 같은 작품의 권으로 정리한다 | 분권 묶음이 같은 작품 안의 권으로 기록한다. |
| 다른 작품 | 관리형 house 복원과 `distinct_work` 관계 | 위와 같다. |
| 합본 필요 | 양쪽 원본을 보류하고 [합본 반영](review.md#검증한-합본의-서재-반영) 뒤 원본을 정리한다. | 합본 채택 전에는 원본을 처분하지 않는다. |
| 다른 작품 혼입 | 해당 부분을 원문 그대로 분리한다([상보적 누락과 합본 후보](#상보적-누락과-합본-후보)). | 분리 결과는 새 입고로 처리한다. |
| 판단 불가·취향 선택 | 사람 검토로 넘기고 묻는 이유와 선택지를 남긴다. | 결정 전에는 처분하지 않는다. |

패치 이전의 사람 관계(그 상당수는 AI 판단이 사람 판단으로 기록된 것)는 AI가 다시 판단하고, 그 결과에 따른 복원·정리도 batch 승인에 포함된다. 패치 이후의 사람 판단은 우선한다([결정 사항 6](../design/quarantine-review-pipeline.md#결정-사항-2026-11-29-확정)). 관계는 AI 의견만으로 만들지 않는다. 사용자가 batch 실행 목록의 수량·plan SHA를 1회 승인하면, 그 목록의 "둘 다 보존"·"다른 작품" 항목에 대해 기존 복원 경로가 복원과 함께 관계를 저장한다(`actor=user_approval`, `assessment_id`, `batch_id`). 항목별 사람 판정은 요구하지 않는다. [재설계의 결정 사항](../design/quarantine-review-pipeline.md#결정-사항-2026-11-29-확정) 참고.

## 요청 범위와 준비

- “AI가 직접 검토해줘”, “이 입고 결과를 직접 살펴봐줘”는 지정 범위의 읽기 전용 조사와 보고로 진행한다. 최근 입고 run인지, 현재 house 전체인지, 과거 격리까지 포함하는지 기록하고, 미지정 범위는 추정해 전수 완료라고 말하지 않는다.
- “이 사본으로 교체해줘”, “검증된 합본을 반영해줘”, “선택한 격리본을 삭제해줘”처럼 명시된 실행 범위는 해당 승인에 따라 처리한다. 현재 대화에서 이미 받은 승인은 유지하며 같은 승인을 다시 요구하지 않는다. 범위 밖 처분이나 영구 삭제는 그에 맞는 승인이 필요하다.
- 실행 중인 입고의 종료 여부, Doctor, 미완료 operation/group, DB projection과 index generation을 확인한다. 문제가 있으면 상태와 검토 영향부터 보고하고, 정상 종료나 최신 index를 가정하지 않는다.
- 운영 DB를 변경하지 않는 일관된 SQLite snapshot(WAL 포함), index SHA·generation, 코드/정책 식별값과 설정, 대상 inventory를 비공개 감사 영역에 고정한다. 대상의 현재 경로·identity·fingerprint·raw SHA, 크기와 mtime, 보호·대표·사람 판정 및 원 operation을 기록한다. 읽기 전후 identity와 SHA가 달라진 결과는 무효로 하고 다시 수집한다. ctime 변화만으로 내용 변경을 단정하지 않는다.

## 판정 지침: 가치 있는 내용과 버려도 되는 차이 (2026-12-01)

2·3단계의 AI 판정은 [처리 원칙](../design/stage3-sweep.md#처리-원칙-2026-12-01-사용자-결정)을 따른다. 같은 작품은 서재에 한 벌이 끝 상태다. "손실"은 버리는 쪽에만 있는 **가치 있는 내용**을 잃는 것이고, 버려도 되는 차이만 있는 사본을 지우는 것은 손실이 아니다.

| 가치 있는 내용 (버리는 쪽에만 있으면 합본·분권·보존) | 버려도 되는 차이 (있어도 한 사본 유지) |
| --- | --- |
| 본편 서사, 빠진 회차·장면, 후속 회차 | 작가 인삿말·후기·연재 공지·감사 인사 |
| 외전·에필로그·특별편(서사가 있는 것) | 사이트·업로더 문구, 광고, 다운로드 안내, 작업자 표식 |
| 다른 결말이나 실질적인 개작(장면·회차가 바뀜) | 오탈자·띄어쓰기·문장부호·인코딩 차이, 줄바꿈·서식, 문장 안 낱말·표현 교정(2026-12-04 사용자 결정) |
| 삽화·표지 등 독서 자산(EPUB) | 같은 내용의 반복, 목차·회차 제목 표기 차이 |

- **이전본에 후기·인삿말만 더 있으면** 합본이나 분권을 하지 않고 `one_copy_ok`로 더 온전한 판(보통 본문이 더 긴 최신본)을 남긴다. 후기 몇 줄 때문에 합본을 만들거나 두 벌을 남기지 않는다.
- **합본**(`merge_needed`)은 **빠진 회차 채우기**다. 가장 온전한 판(보통 최신본)을 기준본으로 두고, 기준본에 빠진 가치 있는 부분만 다른 사본의 원문 구간에서 가져와 제자리에 채운 뒤 다른 사본은 격리한다. 예: 최신본은 500화까지 있지만 305화가 없고 이전본에는 305화가 있다 → 최신본에 이전본의 305화를 채워 넣고 이전본을 정리한다.
- 다른 사본에 기준본에 없는 가치 있는 내용이 **하나도 없으면** 합본하지 않고 `one_copy_ok`로 기준본만 남긴다(후기·인삿말 차이만 있는 이전본 포함).
- 채워 넣을 때 연결 문장을 쓰거나 요약·의역하지 않는다. 원문 구간을 그대로 옮기며, 같은 내용을 두 번 넣지 않는다.
- **둘 다 유지**(`both_preserve_variant`)는 다른 결말·실질 개작·삽화판처럼 독자가 두 판을 따로 읽을 이유가 있을 때만이다. 판단이 애매하다는 이유로 쓰지 않는다. 다른 작품이면 `distinct_work`.
- **사람 검토**(`human_needed`)는 두 판 모두 가치가 있고 하나만 남길 취향 선택이 필요할 때만이다. 읽지 못했거나 기술적으로 막히면 `technical_unresolved`로 남기고 이유를 적는다.
- 판정 이유(`reason`)에는 버리는 쪽에만 있던 차이가 무엇이었고 왜 버려도 되는지(예: "이전본에만 작가 후기 12줄")를 적는다. 읽은 범위(`read_ranges`)를 남긴다.
- 파일 형식이 다른 사본(TXT·EPUB·PDF 등 확장자가 다른 같은 책)은 모두 남긴다(2026-12-01 사용자 결정). 한 사본 유지·합본은 같은 형식끼리만 판단한다. 명시적 형제 권과 패치 이후 사람 판정도 이 지침보다 기존 보호 정책이 우선한다.

### 경계 사례 (2026-12-01 네온 리뷰 보완)

| 상황 | 판정 |
| --- | --- |
| 인코딩·문장부호·NFC만 다른 같은 본문 | 버려도 되는 차이. `one_copy_ok`로 정상 문자가 더 온전한 쪽을 남긴다 |
| 한쪽에 깨진 글자(`�`·물음표 치환·잘린 문장)가 있음 | 깨진 쪽이 가치 있는 내용을 잃은 것이다. 정상 쪽이 그 구간을 다 가지면 `one_copy_ok`(정상 쪽 유지), 깨진 구간을 정상 쪽이 갖지 못하면 `merge_needed`로 정상 구간을 채운다 |
| 성인판과 전연령판(삭제·순화 장면) | 장면 자체가 다르면 실질적으로 다른 판본이다. 사용자가 한 판만 원한다는 기록이 없으면 `human_needed`(질문: 어느 판을 남길지) |
| 연재본과 출간본(교정·개고) | 서사가 같고 교정·문장 다듬기 수준이면 더 정돈된 판(보통 출간본)만 남긴다. 결말·장면이 달라졌으면 `both_preserve_variant` |
| 낱말 교정이 책 전체에 흩어진 두 사본 (2026-12-04 사용자 결정) | 교정 수준 차이는 버려도 되는 차이다. 버리는 쪽에만 있는 본문이 모두 짧은 흩어진 차이(연속 500자 미만)이고 빠지는 장면·회차가 없으면 한 사본만 남긴다. 버리는 쪽에 큰 덩어리(빠진 회차·외전)가 있으면 그 덩어리만 합본으로 채우고, 나머지 교정 차이는 채우지 않는다. 번역이 다른 판처럼 문장 대부분이 다르면 교정이 아니다 |
| 합본과 그 안의 단권 | 단권의 본문이 합본에 다 있으면 `one_copy_ok`(합본 유지). 단권에만 있는 외전·후기 서사가 가치 있으면 `merge_needed` |
| 범위가 겹쳐 이어지는 두 사본(1~300화와 200~500화) | `merge_needed`. 겹치는 구간은 한 번만 넣는다(이어 붙이는 쪽 끝에 줄바꿈이 없으면 `join_newline`) |
| 서로 겹치지 않는 권(1권과 2권) | 중복이 아니다. 둘 다 남는 것이 맞다. 쌍으로 올라오면 `both_preserve_variant`(이유에 "다른 권")로 하고, 묶여 있지 않으면 sweep의 분권 묶음 계획(`volume_case_id`)으로 같은 작품의 권으로 정리한다. 다른 작품이 아니므로 `distinct_work`는 쓰지 않는다 |
| 부록(설정집·인물 소개·작가 Q&A) | 서사가 없어도 작품 정보로 읽을 가치가 있으면 가치 있는 내용이다. 몇 줄짜리 인사·공지면 버려도 된다 |
| 같은 바이트·같은 본문이지만 제목이 다른 파일(오표제) | 본문 기준으로 판정하고, 남길 쪽의 제목이 틀렸으면 이유에 적는다 |

- `human_needed`에는 사람에게 물을 **질문 한 줄**(`question`)과 **선택지 둘 이상**(`options`)이 필수다. 사람이 두 사본을 다시 읽지 않고 고를 수 있게 쓴다.
- 합본 원본에 후기·인삿말처럼 합본에 넣지 않은 구간만 남으면, 합류 검토의 `disposable_spans`(줄 범위·종류·이유)로 지정한다. 지정 구간은 원본 크기의 10%까지이며, 그 밖의 줄은 모두 합본에 있어야 원본이 격리된다.

## 3단계 판정 실행 절차 (단독 실행용, 2026-12-03)

> 2026-12-04부터 표준 3단계는 `sweep` → `sweep-hold`(보류 강등)이고, 판정과 처분은 [열린 검토 정리](#열린-검토-정리-2단계)에서 한다([운영 주기](#운영-주기)). 이 절은 예전 경로(`sweep-assess`·`sweep-plan`·`sweep-apply`)를 다시 써야 할 때만 따른다. 분권 후보(`volume_cases`)는 아직 이 경로로만 처리한다.

강화 3단계의 AI 판정을 한 모델이 혼자 진행할 때의 순서다. 판정 기준은 위 [판정 지침](#판정-지침-가치-있는-내용과-버려도-되는-차이-2026-12-01)과 [경계 사례](#경계-사례-2026-12-01-네온-리뷰-보완), 입력 형식의 원본은 [3단계 설계 4~5장](../design/stage3-sweep.md#4-판정-기록과-실행-assessplanapply의-file_pair-확장)이다.

**권한 경계.** 이 절차가 바꾸는 것은 상태 DB의 판정 기록(`sweep-assess`, 자동 backup)뿐이다. `sweep-plan`까지 진행하고 멈춰 사용자에게 수량과 계획 SHA를 보고한다. `sweep-apply`·`merge-apply`·2단계 `apply`는 사용자가 대화에서 그 계획을 승인한 뒤에만 실행한다. DB를 직접 고치거나 파일을 옮기고 지우지 않는다. 명령이 거부하면 메시지대로 입력을 고치고, 우회하지 않는다. 도서 제목·경로·본문은 공개 문서와 Git에 넣지 않는다.

**실행 위치.** 3단계 코드(`codex/stage3-sweep`)가 합쳐진 checkout의 프로젝트 루트에서 실행한다. `--db`와 `--cache`의 기본값은 실행한 checkout 기준(`backend/project_paths.py`)이라, 다른 worktree에서 실행하면 운영 경로를 반드시 명시한다. 산출물은 비공개 폴더(예: `.dedup_state/audits/stage3-<날짜>/`, `mkdir -m 700`)에 둔다. 시작 전에 입고·정리 작업이 실행 중이 아닌지 확인한다.

```bash
# 변수에 넣은 "PYTHONPATH=..."는 대입으로 읽히지 않는다(command not found). env를 앞에 둔다.
Q="env PYTHONPATH=backend .venv/bin/python backend/quarantine_review.py --db .dedup_state/dedup_decisions.sqlite3"
```

1. **목록.** `$Q sweep --cache .dedup_state/content_maps.sqlite3 --house <house> --output <비공개>/sweep-<n>.json` (약 2분, 읽기 전용). 판정할 것:
   - `pairs` 중 `category`가 `needs_ai`인 쌍(`reasons`가 읽을 초점). 같은 `component`의 쌍은 한 batch에 함께 넣는다(keep 사슬이 batch 안에서 수렴한다).
   - `quarantine_ops`: AI 판정이 없는 schema 20 이전 폴더 승인 격리(2단계 `assess`도 같은 항목을 판정한다. 먼저 기록된 판정을 쓴다).
   - `volume_cases` 중 `classification`이 `review_required`인 분권 후보.
   - `approved_pending`(이전 판정 대기)·`pending_followup`·`format_preserved`·`no_relation`은 판정하지 않는다.
2. **읽기.**
   - TXT 쌍: `$Q pair-packet --cache .dedup_state/content_maps.sqlite3 --left <file_id> --right <file_id> --output <비공개>/pp-<id>.json`. 양방향 빈 구간의 원문 발췌·회차 표지가 나온다. `gaps_truncated`이거나 발췌로 판단이 서지 않으면 packet의 줄 위치로 원문 파일을 직접 읽는다(읽기만).
   - EPUB 쌍: `PYTHONPATH=backend .venv/bin/python backend/ai_review_tools.py --left <경로> --right <경로>`. spine 순서·자산·결함 정보를 본다. 지도의 `problems`(깨진 패키지)도 확인한다.
   - 지도가 없는 파일(`unmappable:*`): 원문을 직접 읽는다. `damaged_text`는 어느 쪽이 정상 문자를 더 갖는지가 초점이다.
3. **판정 작성.** 한 batch 파일(`kind: sweep_assessments`)에 판정을 모은다. `inventory_sha256`은 **이번 판정의 근거가 된 바로 그 sweep 출력**의 값이다.

```json
{"kind": "sweep_assessments", "inventory_sha256": "<sweep 출력의 값>", "source": "sweep",
 "assessments": [
  {"left_file_id": "…", "right_file_id": "…", "left_raw_sha256": "…", "right_raw_sha256": "…",
   "verdict": "one_copy_ok", "preferred_file_id": "<남길 쪽>",
   "reason": "오른쪽에만 작가 후기 12줄; 본문 차이 없음", "read_ranges": [{"chars": 18000}]},
  {"left_file_id": "…", "right_file_id": "…", "left_raw_sha256": "…", "right_raw_sha256": "…",
   "verdict": "human_needed", "reason": "성인판과 전연령판, 장면이 다름",
   "question": "어느 판을 남길까요?", "options": ["성인판", "전연령판"], "read_ranges": [{"chars": 30000}]},
  {"operation_id": 123, "verdict": "one_copy_ok", "keep_file_id": "…", "discard_raw_sha256": "…",
   "keep_raw_sha256": "…", "reason": "…", "read_ranges": [{"chars": 9000}]},
  {"volume_case_id": "…", "source_revision": "…", "selected_file_ids": ["…", "…"],
   "target_folder_name": "…", "reason": "1~3권이 같은 작품의 연속 권"}
 ]}
```

   - 쌍 값(`*_file_id`·`*_raw_sha256`)은 sweep의 쌍에서, 격리 값은 `quarantine_ops[].inventory`에서, 분권 값은 `volume_cases[]`에서 그대로 옮긴다.
   - 판정: `one_copy_ok`(남길 쪽 `preferred_file_id` 필수) · `merge_needed`(빠진 회차 채우기, 아래 5) · `both_preserve_variant`(실질적으로 다른 판본·다른 권) · `distinct_work` · `foreign_insert` · `technical_unresolved` · `human_needed`(`question`과 선택지 둘 이상 필수). 판단이 애매하다는 이유로 둘 다 유지하지 않는다.
   - `reason`에는 버리는 쪽에만 있던 차이와 버려도 되는 이유를, `read_ranges`에는 실제 읽은 문자 수를 적는다.
   - batch 크기는 성분 단위로 수십 쌍. 기록할 때마다 sweep이 다시 계산되므로 너무 잘게 나누지 않는다.
4. **기록.** `$Q sweep-assess --cache .dedup_state/content_maps.sqlite3 --house <house> --temp <temp> --batch <batch.json>`. lock 안에서 sweep을 다시 계산해 inventory SHA가 같아야 하고, 하나라도 어긋나면 batch 전체를 거부한다(그 사이 파일이 바뀌었으면 1부터). 기록된 쌍은 다음 sweep에서 `approved_pending`·`pending_followup`으로 바뀌어 다시 읽지 않는다. 남은 `needs_ai`가 없어질 때까지 1~4를 반복하되, 같은 batch ID에 이어 쓰지 않고 batch마다 새 sweep을 쓴다. 이전 batch의 실행되지 않은 판정은 다음 batch가 이어받는다.
5. **합본(`merge_needed`).** 쌍 판정을 기록한 뒤, 기준본(가장 온전한 판)과 채울 원문 구간으로 manifest를 쓰고 `$Q merge-build --manifest <m.json> --output-dir <비공개 0700>` → 삽입 경계·중간·마지막 회차를 읽고 `merge_join_review`(필요하면 `disposable_spans`) 작성 → `$Q merge-plan --build <build.json> --review <review.json> --output <plan.json>`. 형식은 [설계 5장](../design/stage3-sweep.md#5-합본-절차-merge).
6. **계획과 보고.** `$Q sweep-plan --batch <batch_id> --house <house> --temp <temp> --output <비공개>/plan-<n>.json`. 사용자에게 보고한다: 격리(`quarantine`)·관계(`relation`)·관계 취소(`cancel_decisions`)·분권(`volume`)·보류(`hold`)·사람 검토(`human`, 질문과 선택지 목록)·차단(`blocked`, 사유별) 수, `action_count`, `plan_sha256`, 합본 계획의 같은 값. 계획이 예상 밖이면(사람 판정을 건드림, 차단·오류, 판정보다 많은 정리) 여기서 묻는다([도구 실행서의 승인 규칙](ai-review-tools.md#공통-규칙)).
7. **실행(문서화된 계획이면 묻지 않음).** `$Q sweep-apply --plan <plan.json> --house <house> --temp <temp> --confirm-count <N> --confirm-plan-sha256 <SHA>` → 합본 `merge-apply`(같은 확인 값) → 2단계 정리로 격리본 영구 삭제([운영 주기](#운영-주기)의 `queue`·`assess`·`plan --include-cleared`·`apply`, 같은 규칙). 실행 결과가 `needs_review`면 문제 목록을 보고하고 멈춘다.
8. **완료 보고.** 판정 수(종류별)·AI가 읽은 쌍과 문자 수·실행·보류·사람 검토·차단 수를 구분해 보고하고, 남은 `needs_ai`와 사람 질문 목록을 넘긴다.

## 후보와 직접 읽기

1. 지정 범위에서 활성 house의 중복 후보를 수집한다. raw/정규화 동일성, 제목·좌표·alias/work 관계와 **제목에 독립적인** 분산 본문 signature를 함께 살펴본다. 해당 run의 queue·격리 이동뿐 아니라 승인 범위에 속한 과거 및 inactive quarantine을 포함한다. 각 원 keep에서 후속 교체 journal을 따라 현재 활성 보존본까지 연결하고, 입증할 수 없는 계보는 미해결로 남긴다.
2. pair가 없는 단독 house 파일도 제목과 분산 본문을 비교해 오표제를 찾는다. 제목 독립 후보는 공통 광고·인용·체험판이나 다른 작품 혼입을 확인하며, 후보 발견만으로 동일 작품이나 처분을 확정하지 않는다.
3. 양방향 **전체 본문 기계 비교**로 일치·포함, 순서, 추가·누락 후보와 반복을 조사한다. 기계가 비교한 범위와 AI가 실제 읽은 범위를 별도로 기록한다. AI는 제목·목차·시작/중간/끝, 본편·외전·결말과 불일치 주변을 직접 읽고, 필요한 차이는 장 전체로, 넓게 퍼진 차이는 본문 chunk로 확대한다. 초반 미리보기나 요약만으로 전체 의미 검토를 완료했다고 하지 않는다. TXT 원문 위치 또는 EPUB spine/member와 실제 읽은 범위를 남긴다.
4. **자동 처리의 95% 동일성 기준과 AI의 독서 가치 판단을 구별한다.** 직접 검토에서는 숫자 미달만으로 사람이 읽어야 할 사례로 넘기지 않는다. 같은 작품인지, 추가분이 실질적 후속 서사·외전·결말인지, 두 사본을 별도로 읽거나 자산을 보존할 가치가 있는지 판단한다. 작은 고유 문장·오탈자·후기 차이는 두 권 전체를 사람이 읽을 이유가 아니다. bytes·수정시각·파일명 숫자만으로 최신판이나 더 나은 보관본을 정하지 않는다. 이 의미 판단은 자동 규칙 변경이나 형식·형제 권·대표·기존 사람 판정의 실행 보호를 해제한 것이 아니다.
5. 정확히 일치하지 않는 구간이 곧 누락은 아니다. 반복, 순서 변경, 개정·대체 문단과 실제 빠진 서사를 문맥에서 구별한다. 불충분한 표본, decode 실패, 예산 종료, 충돌 또는 계보 미해결은 보류하고 이유를 남긴다. 다른 작품의 격리, 더 가치 있는 사본의 손실, 상당한 양쪽 독서 가치 또는 기존 사람 판정과의 충돌 가능성은 첫 결론을 가린 독립 재검토로 확인한다.

### 사람에게 넘기기 전 분류

| AI 분류 | 의미와 다음 동작 |
| --- | --- |
| 한 사본이면 충분 | 동일한 이야기의 표기·손상·작은 개작 또는 합본에 포함된 단권/외전. 보관 방향과 근거를 제안한다. |
| 분할본 보존 | 실제 회차·EPUB spine이 서로 겹치지 않는 부분. 모두 보존하고 잘못 생성된 중복 관계를 구별한다. |
| 판본·자산 보존 | 다른 결말·실질 외전·삽화·독서 구성이 있어 기본 보존으로 분류한다. 보존 결정 자체에 사람이 전권을 읽을 필요는 없다. |
| 우월본 복구 | 후속 서사·결말·정상 문자를 더 온전히 가진 사본이 있다. 현재 보관 위치와 무관하게 우선 사본을 고른다. |
| AI 병합·추가 조사 | 상보적 누락은 원문 구간 병합 후보로, 반복·순서·해독·깨진 EPUB 참조 등 미해결은 구체적 기술 조사로 남긴다. 미검토를 사람 검토 필요나 보존 가치 없음으로 표시하지 않는다. |
| 사람의 선호·판정 변경 | 양쪽 가치가 확인됐는데 하나만 남길 취향 선택이 필요하거나 기존 명시적 사람 판정을 바꿔야 한다. 묻는 이유와 선택지를 특정한다. |

파일의 보호·대표·managed 판본 상태는 **실행 조건**이다. 자동 분권 묶음에서 생긴 보호와 사람이 별도 판본을 보존하기로 한 판정을 구분한다. 단권·부·외전이라는 이름만으로 독립 보존 가치나 사람 검토 필요를 확정하지 않는다. 합본의 해당 본문 전체가 현재 SHA로 증명되면 내용상 중복으로 분류할 수 있으며, 실제 처분은 관계·대표를 보존하는 별도 계획에서 처리한다.

EPUB은 본문뿐 아니라 실제 읽는 순서와 참조된 이미지·CSS·폰트를 조사한다. 텍스트를 읽을 수 있어도 없는 spine/member 참조가 남은 합본은 패키지 복구·재구성 검증 전까지 정상 분할본을 처분하지 않는다. 파일명에 반복된 전체 회차와 실제 분할 spine 범위를 구별한다.

## 상보적 누락과 합본 후보

후속 본문이 더 많은 사본에 실질적인 중간 서사가 빠졌다면 두 원본을 임시 보존하고 별도 합본 후보를 계획한다. AI는 문맥을 비교해 **기존 원문 구간만 선택·배치**하며 연결 문장 생성, 의역이나 요약으로 새 본문을 만들지 않는다. 반복·재배치·개정으로 설명되는 차이를 억지로 복구하지 않는다.

후보 전체에 대해 각 구간의 원본 SHA·인코딩, 원문 half-open 문자 또는 바이트 좌표와 순서, 앞뒤 anchor, 선택 이유를 기록한다. raw 원문 좌표와 NFC/공백 정규화 등 비교용 좌표를 분리하고 역매핑을 원문과 대조한다. 기록된 출처만으로 후보를 재구성해 실제 후보와 바이트·SHA를 비교하고, 중간과 마지막 회차, 후속 본문·외전·결말, 작품 경계와 중복 삽입을 확인한다. 추가 후기·별도 외전의 경계에서는 제목이 직전 문장이나 삽화 표시에 붙지 않는지도 확인한다. 필요한 공백·줄바꿈도 원문 구간에서 가져와 출처를 기록한다. 검증에 실패하거나 출처가 불명확하면 원본을 유지하고 보류한다.

다른 작품의 본문이 끼어 있다면 동일 작품의 누락으로 병합하지 않는다. 식별한 작품·부분만 원문 그대로 분리하고, 제목을 확인하지 못한 부분은 미상·발췌·범위를 명시해 보존한다. 실제 제목이나 완결 여부를 지어내지 않는다.

## 기록·재개·실행

감사마다 비공개 산출물에 다음을 남긴다. 형식은 도구에 맞게 정하되 각 결과를 원 증거에 연결하고 재현할 수 있어야 한다.

- 범위·승인·시각, snapshot과 index SHA/generation, 코드·정책·설정 식별, inventory와 제외 이유.
- 후보 생성 방법, 당시 및 현재 identity/SHA, 원 operation부터 현재 keep까지 계보와 미해결 사유. 제목 독립 후보와 단독 파일 검사 범위.
- 기계 비교 범위·방법·결과와 AI가 직접 읽은 파일/구간, 관계·완전성·문제·보관 의견, 근거 위치·반대 증거·불확실성 및 독립 검토 결과. AI 의견은 별도 감사 결과로 남기고 사람 decision이나 alias로 위장하지 않는다.
- 합본이 있으면 원문 구간 출처 manifest, 후보 SHA, 재구성 및 회차·결말 검증 결과. 파일별 성공·실패·미검사, 오류·예산 종료와 이어서 할 작업.

중단 후에는 이 산출물과 완료 지점을 읽어 같은 snapshot·설정·코드 및 현재 파일 identity/SHA를 확인한다. 바뀐 입력의 결과는 재사용하지 않고 새 증거로 다시 검사한다. 미완료 후보와 오류부터 이어가며, 옛 실행의 고정 ID나 개수를 현재 대상으로 재사용하지 않는다. 개인정보·본문·파일 목록·DB·감사 packet은 공개 문서나 Git에 넣지 않는다.

승인된 교체·합본 채택이나 삭제는 현재 대상과 SHA를 다시 확인하고 [검토 운영](review.md)의 관리형 root lock, backup, manifest, journal 및 해당 경로의 계획 확인 절차로 처리한다. 선택한 대상의 영구 삭제는 웹 관리의 수량·계획 SHA 확인 경로를 따른다. 실행 후 파일과 journal, Doctor·미완료 작업 및 프로젝트·house·확장 index 상태를 확인한다. 감사 결과나 검토자 합의 자체를 실행 승인으로 바꾸지 않는다.

### 판정 결과와 실제 반영 대조

기존 검토를 이어가거나 정리 완료를 보고하기 전에는 감사의 case/file ID·원본 SHA를 현재 활성 파일·열린 review·처분 journal과 대조한다. 열린 검토큐에 없는 사본 쌍도 양쪽이 아직 서재에 남아 있는지 확인한다. 과거 `prefer_A/B`·한 사본 보관 의견만으로 실행됐다고 간주하지 않으며, 현재 SHA가 같은 근거만 재사용한다. 기계 비교만 있는 사례와 AI가 차이를 읽고 판단한 사례를 구별한다.

보관 의견이 있어도 대표·판본·사람 판정·합본용 원본 보존과 충돌하면 해당 사유를 남긴다. 여러 쌍이 같은 파일을 참조할 때는 보관 대상이 다른 처분의 삭제 대상인지 확인하고, 새로운 상대와의 동일성을 단순한 관계 전이로 추정하지 않는다. 승인된 처분마다 보관본과 격리본의 현재 SHA, journal 완료와 연결 review의 종료를 확인한다. 보고에는 **AI 판정 완료·실제 반영 완료·보존/보류·추가 AI 검토 필요** 수와 중복 집계 여부를 따로 적는다. 감사 완료를 전체 파일 정리 완료로 표현하지 않는다.

보고에는 조사 범위·후보와 검사/미검사 수, 기계 비교와 AI 직접 읽기 범위, 판정 근거, 오류·보류·남은 작업을 구분한다. 감사 완료는 설정한 범위의 완료이며 전수 의미 검증이나 실제 반영 완료의 증명이 아니다.

## 도구 사용 한계

현재 `copy_selection.assess_copy_pair`는 기존 95%와 구별한 양방향 정렬·복구 후보를, `content_recall`은 제목 독립 본문 스케치를 계산한다. auditor 결과의 `copy_selection`, `copy_selection_diagnostic`, `coverage_reasons`를 함께 확인한다. 진단만 있는 결과는 동일성 통과가 아니며, `ai_review_merge`는 실제 병합 완료가 아니다.

과거 fingerprint에 스케치가 없을 때는 `--content-recall-sweep`으로 기존 읽기·파일 한도 안에서 보완할 수 있다. 기존 fingerprint는 다시 쓰지 않는다. 부족한 스케치·읽기 실패·예산 종료를 전 서재 후보 회수 완료로 보고하지 않는다. `run_audit` API의 `cache_write=False`는 읽기 전용 cache 조회를 지원한다. CLI의 state DB 지정은 기본 writable이므로 운영 DB 대신 감사 snapshot을 사용하고, 일반 `--full-fingerprint-sweep`과 읽기 전용 스케치 보완을 구별한다.

이들을 연결한 단일 전수 감사·계보 추적·AI 의미 검토·재개 명령이 모두 제공되는 것은 아니다. 필요한 위치 발췌·현재 계보 조회가 없으면 비공개 임시 수집과 AI 원문 검토로 이어가고, 자동화되지 않은 부분과 미검사 범위를 명시한다. 현재 구현과 AI가 수행할 역할은 [중복 판정 사양](../SPEC/duplicate-policy.md)을 따른다.

## 반복 검토용 읽기 도구

`backend/ai_review_tools.py`는 두 파일의 현재 identity·SHA를 확인하는 **읽기 전용 증거 도구**다. 기존 자동 중복 판정·95% 기준·파일 이동에는 연결하지 않는다. 출력은 같은 이야기인지, 어느 사본을 격리할지 결정하지 않는다.

```bash
PYTHONPATH=backend .venv/bin/python backend/ai_review_tools.py \
  --left /private/example/left.txt --right /private/example/right.txt
```

`--output`은 이미 존재하는 권한 `0700` 비공개 디렉터리의 새 파일에만 기록한다. 개인 경로·본문·자산 목록이 포함되므로 공개 문서나 Git에 저장하지 않는다.

- TXT: NFC·공백 정규화 동일/포함, 같은 단위·번호의 회차 본문, 반복된 회차 키를 분리한다. 회차 전체 일치와 표본 일치를 혼동하지 않는다. UTF-8→CP949 대체 투영의 원문 일치와 정규화 일치도 별도로 보고한다. 호환 문자·soft hyphen 비교는 진단용 파생 값이다.
- EPUB: spine 순서·본문·참조 자산 SHA 차이와 누락 참조를 보여 준다. 본문이 같아도 삽화·판본 가치가 같다는 뜻은 아니다. 공통 목차가 부분 포함을 가릴 수 있으며 해석하지 못한 참조나 구조는 `unresolved`로 남긴다.
- 읽기 예산·엄격한 디코딩·구조 검사·변경 감지에 실패하면 미해결이다. 도구가 제시하지 못한 차이나 의미 판단은 원문 검토로 이어간다.

공통화 검증에는 현재 검토 후보뿐 아니라 기존 사람 `distinct_work`·판본 보존·동일 본문 판정과 관리 중인 형제 권을 대조군으로 넣는다. 동일/포함 신호가 나타나도 사람 보존 계약을 해제하거나 자동 격리하지 않는다. 자동 규칙으로 승격하려면 기존 정상 분류와 보호 조건에 미치는 영향을 별도로 입증한다.

### 실제 정리 로직에 도입할 수 있는 범위

`assess_copy_pair`의 사본 선택·복구 후보와 EPUB 전체 reading-payload 비교는 기존 auditor·관리형 정리 경로에 이미 연결돼 있다. 아래 읽기 도구의 추가 신호는 자동 처분 조건으로 승격하지 않는다. 기존 95% 동일성·형제 권/판본·대표·사람 판정 보호는 계속 적용한다.

| 추가 신호 | 자동화 판단과 남은 조건 |
| --- | --- |
| CP949 대체 투영 | 기존 동일성 조건을 통과한 쌍의 보관 방향 보조 후보다. 전체 decoded 원문이 정확히 투영 일치하고 차이가 한정된 문장부호 손실임을 입증해야 한다. 의도적 `?`·문자/숫자/의미 기호 손실을 구별하는 양성·음성 대조군이 부족해 도입을 보류한다. 정규화 투영 일치만으로 선택하지 않는다. |
| 공통 회차 본문 일치 | 머리말·회차 밖 텍스트·누락 회차를 덮지 못한다. 전체 범위와 순서까지 입증하기 전에는 AI 비교자료로 사용한다. |
| EPUB spine text와 자산 SHA 집합 일치 | 같은 자산의 참조 위치를 바꾸면 이 값들이 같아도 독서 구성이 달라질 수 있다. 기존 전체 reading-payload 검증을 대체하지 않는다. |
| NFKC·soft hyphen 일치 | 손실성 변환이므로 독립적인 동일성·처분·보관 방향 조건으로 사용하지 않는다. |

읽기 도구에서 증거를 얻은 비율은 자동 처분의 안전성 통과율이 아니다. 새로운 조건은 기존 정상 분류·보호 대조군과 실제 양성 사례, 반례 및 실행 직전 SHA 변경 거부를 검증한 뒤 도입 여부를 정한다.

## AI 평가와 사람 검토 분리

승인된 실제 반영에서는 `review_routing.record_ai_review_assessment`로 AI 평가를 review evidence에 기록한다. 사람 `decisions`나 작품 alias를 생성하지 않는다. 관리형 root lock·DB backup·actual run manifest와 현재 SHA 확인을 사용한다.

웹 검토 목록은 `사람 검토`, `AI 후속`, `보존`, `전체`로 나눈다. `preserve`는 보존이 타당한 관계, `ai_followup`은 병합·누락·손상 등 AI 조사, `resolved`는 이미 정리한 관계다. 평가는 근거 파일·SHA와 대상 파일 증거에 연결한다. 기록 시 실제 근거 파일의 SHA를 확인하고 누락·불일치를 거부한다. 조회·상속에도 실제 SHA를 다시 확인하며 누락·변조·심볼릭 링크·일반 파일이 아닌 근거는 사람 검토 기본값으로 되돌린다. 대상 파일 증거가 달라져도 재검토한다. 새로운 검토 관계에는 같은 파일과 유효한 증거를 가진 평가만 이어받는다. DB 관계 없는 물리 파일은 `AI 후속`에 `AI 미검토`로 표시한다. 아직 AI가 보지 않은 항목을 AI 검토 완료로 표시하지 않는다.

검토 수는 **관계·파일·물리 검토함 수를 구분**한다. 사람 검토가 없어도 AI 병합·EPUB 복구가 끝난 것은 아니며, 보존 파일은 검토함 대신 house에 입고할 수 있다. 격리는 영구 삭제와 별개이고 보관본·원본 SHA와 journal을 확인해 보고한다.
