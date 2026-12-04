# AI 작업 도구: 2·3단계 정리 실행서

다른 세션·다른 에이전트(Claude Code, Codex)가 2·3단계 정리를 이어받을 때 쓰는 명령과 기준이다. 판정 기준의 본문(가치 있는 내용과 버려도 되는 차이, 경계 사례)은 [AI 직접 검토 운영](ai-review.md#판정-지침-가치-있는-내용과-버려도-되는-차이-2026-12-01)에 있다. 이 문서는 그 기준을 도구의 수치와 순서로 옮긴다.

## 왜 CLI인가

AI용 도구는 웹 API가 아니라 `backend/` 의 CLI로 둔다(2026-12-04 결정).

- 서버(PM2)는 재시작해야 새 코드를 쓰고, 재시작은 사용자 승인이 필요하다. CLI는 커밋된 코드를 바로 쓴다.
- 출력에 책 제목·경로·본문 발췌가 들어간다. CLI는 `--output`을 비공개 디렉터리(본인 소유 0700)의 새 0600 파일로만 쓴다(이미 있는 파일·symlink는 거부, `mutation_io.write_private_new`). `$B plan`·`$B apply`의 표준 출력은 수량·확인값 요약뿐이고 전체 내용은 `--output` 파일에 있다. `$E`는 `--output`이 필수이고, `$Q`는 `--output`을 빼면 표준 출력에 전체를 낸다(작업 폴더 파일로 쓰는 것이 원칙). HTTP 응답·서버 로그로 내보내지 않는다.
- 실행 단계는 이미 CLI의 확인값(`--confirm-count`·`--confirm-plan-sha256`)으로 승인을 묶는다. 같은 모양으로 이어진다.
- 서버가 꺼져 있어도 된다. 다만 운영 DB를 바꾸는 명령 전에는 서버 작업이 없는지 확인한다(아래 공통 규칙).

모든 명령은 저장소 루트에서 `PYTHONPATH=backend .venv/bin/python backend/<도구>.py <하위 명령> --help`로 인자를 확인할 수 있다. 아래에서는 `$E`=`backend/review_evidence.py`, `$Q`=`backend/quarantine_review.py`, `$B`=`backend/review_batch.py`로 줄여 쓴다.

## 공통 규칙

- **작업 폴더.** 실행마다 `.local_docs/review/<이름-날짜>/`를 `mkdir -m 700`으로 새로 만든다. `--output`은 새 파일로만 쓰이고 덮어쓰지 않는다(같은 이름·symlink·0700이 아닌 폴더면 실패한다). `.local_docs/`는 Git에 넣지 않는다.
- **쓰기 범위.** `$E`의 모든 명령과 `$Q merge-suggest`·`merge-build`·`merge-plan`, `$B plan`은 운영 DB를 읽기만 한다. `$Q sweep-hold`·`assess`는 DB만 쓴다. `$B apply`·`$Q merge-apply`·`$Q apply`는 파일과 DB를 관리형 경로(root lock·backup·manifest·journal)로 바꾼다.
- **바꾸기 전 확인.** 쓰는 명령 전에 `curl -s 127.0.0.1:9012/api/jobs`의 `data[]`(작업마다 `state`)에 `running`·`queued`·`pending`·`starting` 작업이 없어야 한다. Doctor는 명령이 스스로 확인한다.
- **승인.** 문서화된 절차로 만든 계획의 `apply`는 묻지 않고 실행한다(2026-12-04 사용자 지시: 이미 문서화된 실행은 묻지 않는다). 실행한 계획 SHA·수량·영구 삭제 용량·결과는 보고에 남긴다. 묻는 것은 문서에 없는 실행(새 종류의 동작·우회·수동 DB 수정)과 계획이 예상 밖일 때(사람 판정을 건드림, 차단·오류가 남, 정리 대상이 판정한 것보다 많음)뿐이다. 항목별 승인을 요구하지 않는다. 판정은 AI 의견이고(`actor=user_approval`), 사람 판정은 뒤집지 않는다.
- **판정은 사람 대신이 아니다.** 아래 분류(`triage`)와 시험(`merge-trial`)은 읽을 순서를 정하는 제안이다. 버림·합본 판정은 AI가 근거를 읽고 이유를 적어야 한다.

## 에이전트 작업 순서: 묻지 않고 차례대로 (2026-12-04 사용자 지시)

이 문서로 2단계를 이어받는 에이전트(Codex·Claude Code)는 아래 순서를 **묻지 않고** 끝까지 진행한다. 사용자에게 묻는 것은 아래 멈춤 지점뿐이다. "계속할까요", "다음은 무엇을 할까요", 항목별 확인, 이미 이 문서가 정한 선택을 묻지 않는다.

### 멈춤 지점 (여기서만 묻는다)

1. **문서에 없거나 예상 밖인 실행.** 파일·DB·채택 증거를 바꾸는 `apply`(`$B apply`·`$Q apply`·`$Q merge-apply`·`$Q merge-amend-apply`)는 이 문서의 절차로 만든 계획이면 묻지 않고 실행·검증·기록한다(위 공통 규칙, 2026-12-04 사용자 지시). 새 종류의 동작·우회가 필요하거나 계획이 예상 밖이면 그 계획을 보이고 묻는다.
2. **사람만 정할 수 있는 판단.** 아래 "열어 두는 쌍"의 `human_needed`(어느 번역을 남길지, 잘린 장면의 판 선택 등). 이것은 따로 묻지 않고 보고의 "사람 판단 필요" 목록에 모아 둔다. 그 쌍 때문에 나머지 작업을 멈추지 않는다.

push·서버 재시작·사람 판정 뒤집기·`.local_docs/` 밖으로 도서 정보 쓰기는 하지 않는다. 이것들은 묻지도 않는다(사용자가 따로 시킬 때만).

### 순서

0. **시작 점검.** `git status`(기존 수정 보존), [TODO](../TODO.md)의 2·3단계 항목, `/api/jobs` 유휴, 가장 최근 `.local_docs/review/stage2-*/`의 `holds.json`(아래). 이전 산출물은 새 `gather`가 같은 관계를 같은 두 raw SHA로 내고, 그 쌍의 `holds.json` 항목의 `raw_sha256`·`evidence_version`(`review_evidence.EVIDENCE_VERSION`)이 지금과 같을 때만 그 쌍에 다시 쓴다. 관계 수가 같아도 SHA·보호 상태·판정이 바뀌었을 수 있으므로 수만 보고 재사용하지 않는다. 어긋난 쌍은 새 작업 폴더에서 1부터 한다.
1. **근거.** `gather` → `coverage` → `triage` → `packet`(아래 "1. 근거 모으기"). TXT 합본 후보가 있으면 `merge-trial`도 백그라운드로 돌려 둔다(수십 분 걸린다).
2. **판정.** 분류를 이 순서로 읽는다: `discard_candidate` → `guarded` → `read_needed`·`keep_would_be_lossy` → `low_overlap`·`partial_overlap` → `keep_not_in_house` → `merge_candidate`(`merge-trial` 결과로) → `epub` → `read_error`. 쌍마다 결과 하나를 낸다: `discard`·`decide`·`merge`·`accept`·`extract`, 또는 열어 둠. 섞인 다른 작품의 글을 찾으면 아래 "합류 검토 기준"의 분기(`extract`·`removals`)를 따른다. 판정 기준은 [AI 직접 검토 운영](ai-review.md#판정-지침-가치-있는-내용과-버려도-되는-차이-2026-12-01)과 아래 표다. 애매하면 묻지 말고 지우지 않는 쪽(`decide`나 열어 둠)을 고른다.
3. **배치 나누기.** 결정 파일을 다음처럼 나눈다.
   - 배치 A: 일반 판정(`decide`·`discard`·`accept`·`merge`·`extract`·`human`).
   - 배치 C: 이전의 둘 다 유지 판정을 뒤집는 버림(`supersedes`). 뒤집는 판정의 메모와 날짜를 보고에 따로 적는다.
   - 다음 배치: 앞 배치가 적용돼야 계획할 수 있는 것(같은 남길 사본의 두 번째 `handover`, 전권 사본이 판본에 들어간 뒤의 나머지 권, `accept`한 파일의 상대 버림). 결정 파일만 만들어 두고 앞 배치 적용 뒤 바로 계획한다.
4. **계획.** `draft-batch` → `plan`. `plan`이 항목을 거부하면 묻지 말고 그 항목을 빼서 `holds.json`에 거부 메시지와 함께 적고 다시 계획한다. 거부가 도구의 빈틈이면(정당한 판정인데 경로가 없음) 아래 "기능 보강"으로 간다.
5. **보고하고 멈춤(멈춤 지점 1).** 배치마다 수량(`counts`), 영구 삭제 용량, 인계 방식 수, 뒤집는 판정, `--confirm-count`·`--confirm-plan-sha256`, 열어 둔 쌍의 요약을 한 메시지로 보이고 "A와 C를 모두 승인하는지" 같은 한 질문으로 끝낸다.
6. **승인 뒤 실행.** 배치마다 직전에 `/api/jobs` 유휴 확인 → `apply --output <작업 폴더의 새 파일>`(승인한 배치 순서대로) → 검증. 공통: 결과 `status`가 `succeeded`, Doctor 0건. 액션마다 끝난 조건이 다르다.
   - `discard`: 버린 파일 영구 삭제, 남길 사본의 SHA가 계획의 `raw_sha256` 그대로, 인계했으면 남길 사본이 보호 대표, 관계 `superseded`.
   - `decide`: 관계 `decided`. 입고 대기 파일은 원래 자리로 돌아감(`restored`).
   - `merge`: 서재 합본의 SHA가 계획의 `candidate_sha256`(원본 SHA가 아니다), 원본 격리, 관계 `superseded`.
   - `accept`·`extract`: 처리함에 들어갔을 뿐 아직 입고 전이다. Folderling을 한 번 돌려 서재에 등록되고 SHA가 승인값과 같은지 본 뒤에야 그 파일을 쓰는 다음 계획(상대 버림 등)을 만든다. `extract`의 원래 관계는 열린 채 남는 것이 정상이다(분리본 입고 뒤 다음 배치에서 섞인 사본을 처리).
   하나라도 어긋나면 다음 배치를 실행하지 않고 원인을 진단해 보고한다. `apply`가 도중에 멈췄거나 합본이 `needs_review`(종료 코드 1)면 판정과 진행 상태가 DB에 남아 있다(`review_batch_run:<계획 SHA>`). 원인을 본 뒤 같은 계획·같은 확인값으로 `apply`를 다시 실행하면 남은 단계만 이어 간다(새 승인 아님).
7. **기록과 커밋.** [TODO](../TODO.md)의 해당 항목에 수량만 적는다(도서명·경로 없이). main에 바로 커밋하고 push하지 않는다.
8. **다음.** 3의 "다음 배치"를 바로 계획해 5로 간다. 격리 정리 계획에서 합본 원본이 `merge_not_fully_covered` 등으로 막히면 `$Q merge-amend-plan --candidate <후보 SHA 앞 16자>`로 남은 줄을 모두 읽는다. 후기·공지·배너뿐이면 `merge_proof_amendment_request`(`candidate_sha256`·`reason`·합류 검토와 같은 `disposable_spans`)를 써서 `--request`로 계획하고 5로 간다. 본문이 있으면 보충하지 않고 원본을 격리함에 둔다([합본 원본의 영구 삭제](../design/stage3-sweep.md)). 남은 열린 관계가 있으면 다음 분류로 2부터 이어 간다. 판정할 것이 열어 둔 쌍만 남으면 최종 보고를 하고 끝낸다.

### 열어 두는 쌍과 `holds.json`

다음은 판정하지 않고 열어 둔다. 작업 폴더의 `holds.json`에 `{"review_id", "reason", "needs", "raw_sha256": {file_id: SHA}, "evidence_version"}`로 적어 다음 에이전트가 같은 바이트를 다시 읽지 않게 한다(`needs`: `human_needed`·`tool_missing`·`revision_over_cap`·`person_decision`·`reread_after_change`). SHA는 `gather`가 낸 두 파일의 값이다.

`holds.json`은 다음 에이전트용 비공개 메모일 뿐이라 대시보드·검토 화면은 그 관계를 계속 `AI 검토 대기`로 센다. `needs`가 `human_needed`인 쌍은 같은 배치에 `human` 동작(`review_id`, `raw_sha256`, `reason`, `classification`, `evidence_path`, `evidence_sha256`)으로 넣는다. 승인하면 그 관계에 `human` 경로의 AI 의견(`ai_review_assessment`)이 두 파일의 바이트·증거 파일 SHA에 묶여 기록되고, 화면에서 `사람 확인`으로 넘어간다. 판정(`decisions`)은 만들지 않고 파일도 옮기지 않는다. 파일이 바뀌면 경로가 사라져 다시 AI 대기가 된다. 이미 있는 둘 다 유지 판정과 같은 쌍의 관계는 다음 원버튼이 `superseded`로 닫으므로 넘기지 않아도 된다(2026-12-04 운영: `person_decision` 3건과 배열 차이 메모 2건이 이렇게 닫혔다).

| 경우 | `needs` |
| --- | --- |
| 복원 흐름 또는 패치 이후의 사람 판정이 있는 쌍(`plan`이 `person's decision`으로 거부) | `person_decision` |
| 이전 판정 메모가 회차 배열·재편 차이를 말함(문장 포함률은 순서를 못 본다) | `human_needed` |
| 어느 번역·어느 판을 남길지 골라야 함, 잘린 장면의 다른 판이 겹침 | `human_needed` |
| EPUB 본문 비교가 필요함 | `tool_missing` |

원문을 읽어 개정 차이(문장을 고쳐 쓴 판)가 교정 상한(15%)을 넘는 같은 작품의 두 판임을 확인했으면 열어 두지 않고 `decide same_work_distinct_variant`(`variant_kind: revision`)로 둘 다 유지해 닫는다. 다른 작품이면 `distinct_work`로 닫는다. 지우지 않는 판정이므로 묻지 않는다. `merge-trial`의 `not_covered`는 그 자체로 판본의 근거가 아니다. 추천 manifest가 구간을 놓쳤거나 순서·인코딩·포함 계산 문제로도 난다. 원문에서 개정 차이를 확인하지 못했으면 `tool_missing`으로 열어 둔다.

### 기능 보강 (도구가 막을 때)

정당한 판정을 도구가 막으면 일회성 스크립트로 우회하지 않고 해당 모듈(`review_batch.py`·`review_evidence.py`·`quarantine_review.py`)을 고친다. 반영 전 코드에서 실패하는 회귀를 `public_tests/`에 더하고, 관련 테스트와 전체 `pytest public_tests`를 통과시킨 뒤 이 문서와 TODO를 같은 커밋에서 고친다. Doctor·identity·SHA·대표/판본·사람 판정 보호를 약하게 만드는 변경은 하지 않는다. 그런 변경이 필요해 보이면 그 쌍을 `tool_missing`으로 열어 두고 보고한다.

## 기준 수치

| 수치 | 값 | 쓰는 곳 | 뜻 |
| --- | --- | --- | --- |
| 덩어리 | 정규화 500자 | `triage`(`BLOCK_CHARS`), `merge-suggest`·`merge-build`(`MIN_INSERT_CHARS`) | 한쪽에만 있는 연속 본문이 이보다 길면 장면·회차(가치 있는 내용)로 본다. 짧으면 흩어진 교정이다 |
| 포함 | 85% | `triage`(`CONTAINED_SHARE`) | 버릴 쪽 문장의 이만큼이 남길 쪽에 있어야 버림 후보다 |
| 거의 안 겹침 | 15% | `triage`(`LOW_OVERLAP_SHARE`) | 양쪽 다 이보다 적게 겹치면 다른 작품일 가능성이 높다 |
| 합본 겹침 | 50% | `triage`(`MERGE_OVERLAP_SHARE`) | 양쪽에 덩어리가 있어도 어느 쪽도 절반 이상 겹치지 않으면 회차가 빠진 사본이 아니라 모음집이나 두 작품이 든 파일이다. 합본하면 작품이 섞인다 |
| 교정 상한 | 원본의 15% | 합본 포함 판정(`MAX_REVISION_SHARE`) | 교정으로 본 줄이 이보다 많으면 교정이 아니라 개작이다(`too_much_revision`) |
| 버려도 되는 구간 | 원본의 10% | 합류 검토 `disposable_spans`(`MAX_DISPOSABLE_SHARE`) | 후기·공지처럼 합본에 넣지 않는 줄의 상한 |

2026-12-04 사용자 결정으로 문장 안 낱말·표현 교정은 버려도 되는 차이다. 그래서 "버릴 쪽에만 있는 본문이 모두 500자 미만의 흩어진 차이"이면 한 사본만 남기고, 500자 이상 덩어리가 양쪽에 있으면 합본을 시도한다. 번역이 다른 판처럼 문장 대부분이 다르면 교정이 아니다(포함률이 낮아 `triage`가 버림 후보로 올리지 않는다).

## 3단계: 후보를 열린 관계로 강등

```bash
D3=.local_docs/review/stage3-<날짜>; mkdir -m 700 $D3
PYTHONPATH=backend .venv/bin/python backend/content_map.py coverage            # 지도가 채워졌는지(새 입고분은 backfill)
PYTHONPATH=backend .venv/bin/python $Q sweep --output $D3/sweep.json             # 읽기 전용 후보 목록(--summary 없이)
PYTHONPATH=backend .venv/bin/python $Q sweep-hold --report $D3/sweep.json --dry-run  # 열릴 관계 미리보기
PYTHONPATH=backend .venv/bin/python $Q sweep-hold --report $D3/sweep.json            # DB에 열린 관계만 쓴다(파일 무변경)
```

`sweep-hold`는 판정·처분하지 않는다. 열린 관계는 아래 2단계가 처리한다. 내용 지도 cache가 먼저 채워져 있어야 한다([3단계 설계](../design/stage3-sweep.md)).

## 2단계: 열린 관계 정리

### 1. 근거 모으기

```bash
D=.local_docs/review/stage2-<날짜>; mkdir -m 700 $D
PYTHONPATH=backend .venv/bin/python $E gather   --output $D/items.json
PYTHONPATH=backend .venv/bin/python $E coverage --items $D/items.json --output $D/coverage.json
PYTHONPATH=backend .venv/bin/python $E triage   --items $D/items.json --coverage $D/coverage.json --output $D/triage.json
PYTHONPATH=backend .venv/bin/python $E packet   --items $D/items.json --coverage $D/coverage.json --triage $D/triage.json --output $D/packet.txt
```

- `gather`: AI 평가가 없는 열린 관계와 양쪽 파일 상태·raw SHA. 이 SHA가 AI가 읽은 바이트다. 예전 AI 평가(`preserve`·`ai_followup`)가 있는데 아직 열린 관계는 빠지므로, 열린 관계를 모두 닫으려면 `--include-assessed`로 한 번 더 모은다(2026-12-04 운영에서 22건이 이렇게 남아 있었다).
- `coverage`: 양방향 문장 포함률, 한쪽에만 있는 구간의 수·덩어리(`blocks`·`block_chars`)·흩어진 차이(`scattered_chars`)·가장 긴 구간 발췌. strict 디코딩이 안 되는 TXT는 `lossy_decode`와 깨진 글자 위치(`damage`, 파일을 10등분한 분포)를 낸다. 파일을 모두 읽으므로 수백 쌍이면 수 분 걸린다.
- `triage`: 쌍마다 분류 하나를 붙인다. 파일을 읽지 않는다.
- `packet`: 사람이 읽듯 훑는 한 덩어리 텍스트. `--class discard_candidate`처럼 분류를 골라 줄일 수 있다.

| `triage` 분류 | 다음 행동 |
| --- | --- |
| `discard_candidate` | `discard` 쪽의 고유 구간 발췌를 읽고, 교정·후기·서식 차이뿐이면 버림 판정 |
| `merge_candidate` | 양쪽에 덩어리가 있다. 아래 합본 절차 |
| `guarded` | 버릴 수 있는 쪽이 보호·대표다. 읽고 버림이 맞으면 `discard`로 적는다. `plan`이 대표 인계 방식을 정하거나 거부한다(아래 "대표 인계") |
| `keep_not_in_house` | 남길 쪽이 입고 대기다. 먼저 `accept`하고 입고된 뒤 다음 배치에서 버린다 |
| `keep_would_be_lossy` | 남길 쪽이 깨진 파일이다. 원문을 읽고 정상 쪽을 남기도록 다시 판단한다 |
| `low_overlap` | 겹침이 거의 없다. 발췌로 다른 작품인지 확인하고 `decide distinct_work` |
| `partial_overlap` | 양쪽에 덩어리가 있지만 절반도 겹치지 않는다. 모음집·두 작품 묶음인지 읽는다. 합본하지 않는다 |
| `format_differs` | 확장자가 다른 같은 책은 모두 남긴다(2026-12-01 결정). 처분하지 않는다 |
| `epub` | EPUB끼리는 합본이 안 된다. 읽고 판정하거나 `tool_missing`으로 열어 둔다 |
| `read_needed` | 한쪽에만 덩어리가 있거나 교정이 포함 기준을 넘는다. 원문을 읽는다 |
| `read_error`·`stale` | 읽기 실패 또는 gather 뒤 파일이 바뀜. `stale`은 다시 gather |

### 2. 판정을 배치로

AI는 쌍을 쪽(left/right)으로 적은 결정 파일(초안)을 쓴다. 이유에는 버리는 쪽에만 있던 차이와 버려도 되는 까닭을 적는다. `draft-batch`가 쪽을 `file_id`로 바꾼 최종 배치(`open_review_batch`)를 만들고, `$B plan --items`가 AI가 읽은 SHA를 채운다. 최종 배치를 손으로 쓰지 않는다.

```json
{"decisions": [
  {"review_id": 1, "action": "discard", "discard": "right", "reason": "이쪽에만 있는 1.2만 자는 668곳의 짧은 표기 차이"},
  {"review_id": 2, "action": "decide", "verdict": "distinct_work", "reason": "현대물과 무협, 본문이 겹치지 않음"},
  {"review_id": 3, "action": "accept", "accept": "left", "reason": "입고 대기본이 더 온전함(다음 배치에서 기존본 버림)"},
  {"review_id": 4, "action": "merge", "build": "<build.json>", "join_review": "<join_review.json>", "reason": "기준본 뒤에 외전 채움"},
  {"review_id": 5, "action": "extract", "extract": "left", "start": 120400, "end": 151900, "name": "<새 파일 이름>.txt", "reason": "서재에 없는 다른 작품의 게시글"}
]}
```

```bash
PYTHONPATH=backend .venv/bin/python $E draft-batch --items $D/items.json --decisions $D/decisions.json --output $D/review_batch.json
PYTHONPATH=backend .venv/bin/python $B plan --batch $PWD/$D/review_batch.json --items $PWD/$D/items.json --output $PWD/$D/review_plan.json
```

`extract`는 그 쪽 파일(활성 서재 TXT만)의 디코딩된 글자 위치 `[start, end)`를 줄 단위로 잘라 처리함 `house`에 새 UTF-8 파일로 쓴다. 정규화 500자 이상이어야 하고, 서재에 같은 바이트의 파일이 이미 있으면 계획이 거부한다(추출할 필요가 없다). 원본은 그대로 남는다.

`plan`은 거부할 것을 거부한다(인계할 수 없는 보호·대표 버림, 서재에 없는 보관본, 한 관계의 두 파일 모두 버림, 대표를 넘겨받을 파일에 같은 배치의 `decide`, 디스크 바이트가 AI가 읽은 SHA와 다름 등). 거부 메시지대로 그 항목을 빼고 다시 계획한다. 계획의 `counts`·`purge`(버릴 파일과 남길 서재 사본)·`purge_bytes`·`confirm`을 사용자에게 보인다.

#### 이전의 둘 다 유지 판정 (`supersedes`)

버릴 파일과 남길 파일(또는 두 판본) 사이에 활성 `same_work_distinct_variant`·`distinct_work` 판정이 있으면 `plan`이 그 decision ID를 보이며 거부한다. 뒤집으려면 결정 JSON의 그 항목에 `"supersedes": [<decision_id>, ...]`를 적는다. 계획의 `purge[].supersedes`에 나오므로 승인이 그것까지 덮는다. 뒤집는 판정의 메모(`decisions.note`)와 근거를 읽고, 뒤집는 버림은 배치 C로 따로 계획해 보고에서 따로 보인다(다른 버림과 한 계획에 묻어 두지 않는다). 사람의 판정은 뒤집지 못한다: 패치 이후 사람 판정, 그리고 언제든 복원 흐름에서 사람이 남긴 판정(`evidence.actor = local_user`). 뒤집힌 판정은 활성으로 남아 버린(비활성) 파일을 가리킨다.

#### 대표 인계 (보호·대표 파일 버림)

버릴 파일이 관리 판본의 대표면 `plan`이 남길 파일을 보고 셋 중 하나를 고른다. 고른 방식은 계획의 `purge[].handover`에 나오므로 승인이 그것까지 덮는다. 합본도 같은 규칙이다(아래 "합본"). 규칙은 `backend/representative_handover.py` 한 곳에 있다.

| `handover` | 남길 파일 | 실행 |
| --- | --- | --- |
| `handover` | 판본에 묶이지 않은 서재 파일(보호 아님) | 남길 파일을 그 판본의 관리 멤버로 붙인 뒤, 격리가 대표·보호를 남길 파일로 옮긴다 |
| `transfer` | 같은 판본의 멤버 | 격리가 대표·보호를 남길 파일로 옮긴다 |
| `sole_member` | 같은 작품의 다른 활성 판본의 대표 | 버릴 파일이 자기 판본의 유일한 활성 파일일 때만. 그 판본은 파일 없이 남는다 |

거부하는 것: 대표가 아닌 보호 파일, 관리 서재 파일이 아닌 대표, 다른 작품, 대표가 아닌 관리 멤버를 남길 파일로 삼기, 버릴 대표의 판본에 다른 파일이 남음, 두 파일(또는 두 판본) 사이의 패치 이후 사람 판정. 한 배치에서 한 남길 파일이 두 대표를 받거나(`handover`·`transfer`) 두 인계가 같은 판본을 바꾸면 거부한다. `sole_member`는 남길 파일의 판본을 바꾸지 않으므로 여러 권이 한 전권 사본으로 한 배치에 갈 수 있다. 전권 사본이 아직 판본에 없으면 첫 배치에서 한 권만 `handover`로 넘기고, 나머지 권은 다음 배치에서 `sole_member`로 버린다. 패치 이전 `same_work_distinct_variant` 판정은 막지 않으며, 버린 뒤 비활성 파일을 가리킨 채 남는다.

### 3. 승인 뒤 실행

```bash
PYTHONPATH=backend .venv/bin/python $B apply --plan $PWD/$D/review_plan.json --confirm-count <N> --confirm-plan-sha256 <SHA>
```

`discard`는 같은 실행에서 관리형 격리 뒤 영구 삭제까지 간다(되돌릴 수 없다). 실행 순서는 판정 기록 → 입고 대기 복원·버림 격리 → 영구 삭제 → 합본 → 추출 → 처리함 이동이고, 판정과 함께 승인한 계획과 진행 상태를 DB에 남긴다. 멈춘 배치는 같은 명령으로 재개한다(위 순서 6). 실행 뒤 액션별 끝난 조건(위 순서 6)을 확인해 보고한다.

## 합본

양쪽에 덩어리가 있는 쌍(`merge_candidate`)만 다룬다. TXT끼리만 된다.

```bash
PYTHONPATH=backend .venv/bin/python $E merge-trial --items $D/items.json --triage $D/triage.json --output $D/merge_trial.json
```

`merge-trial`은 쌍마다 양방향으로 `merge-suggest`를 돌려, 합본이 두 원본을 모두 포함하는지(누락 0, 교정 15% 이하) 본다. 분류는 `mergeable`(진행. 보호·대표 원본이 있으면 `needs_handover`가 참이고, 합본 계획이 아래 대표 인계를 정한다), `not_covered`(합본이 원본을 다 담지 못함: 원문을 읽어 개정판이면 `decide`, 확인하지 못하면 열어 둠, 위 "열어 두는 쌍"), `error`(디코딩 실패 등)다. `best_base`는 넣는 양이 적은 기준본이다.

`mergeable` 쌍마다:

```bash
M=$D/merge; mkdir -m 700 $M $M/build_<rid>
PYTHONPATH=backend .venv/bin/python $Q merge-suggest --base <기준본 file_id> --donor <다른 file_id> --output $M/manifest_<rid>.json
PYTHONPATH=backend .venv/bin/python $Q merge-build --manifest $M/manifest_<rid>.json --output-dir $M/build_<rid>
PYTHONPATH=backend .venv/bin/python $E merge-joins --build $M/build_<rid>/<merge-…>.build.json --output $M/joins_<rid>.json
PYTHONPATH=backend .venv/bin/python $E merge-gaps  --build $M/build_<rid>/<merge-…>.build.json [--review <합류 검토>] --output $M/gaps_<rid>.json
```

원본이 `covered=false`면 `merge-gaps`로 빠진 줄을 본다. 범위마다 1부터 세는 줄 번호(합류 검토 `disposable_spans`의 `lines`와 같은 번호), 정규화 문자 수, 본문(길면 앞뒤), 앞뒤 두 줄, 그리고 `found_elsewhere`(범위 글이 합본 어딘가에 있는 비율)를 낸다. `found_elsewhere`가 0.9 이상이면 원본의 장·게시 순서만 다른 글일 수 있어 `duplicate` 후보다. `duplicate`는 합본에 그 줄이 원본만큼 있을 때만 면제되므로(`merge-candidates-5`) 지정 뒤 `merge-gaps --review`로 남은 줄을 다시 본다. 나머지는 읽고 후기·공지·광고면 그 종류로 지정하고, 본문이면 manifest를 고친다. `--review`를 주면 이미 지정한 범위는 빠진다. 2026-12-04 운영에서 "합본해도 미포함" 5쌍 중 4쌍의 빠진 줄은 대부분 순서만 다른 글이었다.

`merge-joins`는 삽입마다 앞뒤 두 줄, 삽입 처음·끝 두 줄, 다른 사본에서 그 덩어리의 원래 앞뒤 두 줄, 그리고 신호를 낸다.

- `seamless_before`·`seamless_after`: 다른 사본에서 덩어리 앞(뒤) 줄이 합본의 앞(뒤) 줄과 같은가. 기준본 끝 뒤에 뒷부분·외전을 붙이는 경우 `seamless_before`가 참이면 이음매가 맞다. 둘 다 거짓이면 같은 자리에 두 사본이 서로 다른 장면을 가진 것이니 원문을 읽는다.
- `urls`·`han_share`: 넣는 덩어리의 URL 수와 한자 비율. 광고·사이트 문구·원문(중국어) 혼입의 신호다.
- 삽입이 문장 중간(`base_before`가 "없었", `base_after`가 "다.")이나 다음 글 머리글 뒤에 들어가면 `merge-suggest`의 줄 diff가 짧은 공통 줄에 끌린 것이다. manifest의 `insert_at`을 장·글 경계로 옮기거나, 이어진 다른 사본 구간을 한 덩어리 span으로 합쳐 다시 `merge-build`한다.

### 합류 검토 기준 (2026-12-04 운영에서 확인)

읽고 아래에 해당하면 합본하지 않는다.

| 넣을 덩어리가 | 판단 |
| --- | --- |
| 원문 음역·광고·사이트 문구뿐 | 합본하지 않는다. 한 사본 정리 대상이다(어느 번역을 남길지 읽고 판단) |
| 짧은 후기·감상 글뿐 | 후기는 버려도 된다. 합본 대신 작은 쪽을 `discard` |
| 다른 작품의 본문(두 작품이 번갈아 섞임) | 합본은 틀렸다. `decide distinct_work` |
| 섞인 다른 작품의 글이 서재 어디에도 없음 | 그 구간을 `extract`로 처리함 `house`에 새 파일로 쓴다. 입고된 뒤 다음 배치에서 섞인 사본을 버리거나 합본한다 |
| 한 사본 중간에 관계의 다른 파일(다른 작품)의 장이 통째로 끼어 있음 | 삽입 없이 `removals`로 그 블록을 잘라 낸 합본을 만든다(`held_by`: 다른 파일). 잘라낸 경계 앞뒤 장 번호가 이어지는지 읽는다. 배치의 `merge`가 섞인 사본만 격리하고 보유 파일은 그대로 둔다 |
| 작가 수정판에서 잘린 장면이고 같은 장면의 다른 판이 겹침 | 넣으면 장면이 두 번 나온다. 사람 판단(`human_needed`) |
| 작은 보호·대표본에 큰 사본을 통째로 붙이는 모양 | 합본보다 대표를 큰 쪽으로 넘기는 것이 맞다. 작은 쪽 고유 구간이 교정뿐이면 대표 인계 `discard` |
| 기준본 끝 뒤의 뒷부분 장·외전·에필로그이고 이음매가 맞음 | 합본한다 |

합본할 쌍은 `merge_join_review`를 쓴다(형식은 [3단계 설계 5장](../design/stage3-sweep.md#5-합본-절차-merge)).

```json
{"kind": "merge_join_review", "candidate_sha256": "<build의 candidate_sha256>", "accepted": true,
 "reason": "기준본 마지막 장면 바로 뒤에 다른 사본의 외전을 붙인다. 다른 사본에서 그 덩어리 앞 두 줄이 기준본 마지막 두 줄과 같다",
 "read_ranges": [{"output_range": [<삽입 시작-300>, <삽입 시작+300>], "what": "삽입 경계"}]}
```

원본이 보호·대표면 합본 계획(`merge-plan`, 배치의 `merge_handovers`)이 원본마다 대표 인계를 정한다. 기준본부터 본다: 첫 대표 원본의 판본이 합본을 받아(`handover`) 합본이 그 판본의 보호 대표가 되고, 다른 대표 원본은 같은 작품의 다른 판본에 혼자일 때만 `sole_member`로 격리된다. 인계할 수 없는 원본(다른 작품, 판본에 다른 파일이 남음, 대표가 아닌 보호 파일)은 `kept`에 `protected`·`managed_member`와 `no_handover:<이유>`로 남는다. 이전의 둘 다 유지 판정이 두 원본(또는 그 판본) 사이에 있으면 `merge` 항목에도 `supersedes`가 필요하다. 단독 `$Q merge-plan`도 같은 검사를 한다: 사람의 판정(복원 흐름의 `local_user`는 언제든)은 `human_relation_between_sources`로 막고, 그 밖의 판정은 `--supersedes <id> ...`로 이름 대야 한다(`decision_between_sources:<id>`).

그 뒤 결정 파일에 `merge` 항목을 넣어 위 2·3과 같이 `draft-batch` → `plan` → 승인 → `apply`한다. 승인한 apply가 `merge_needed` 판정을 기록하고 합본 입고와 원본 격리를 한다. 격리된 원본은 다음 격리 정리가 영구 삭제한다.

### 중단된 합본의 재개

배치 apply가 합본 도중 멈추면 같은 배치 계획으로 `$B apply`를 다시 실행하는 것이 기본이다(진행 상태에서 이어 간다). 배치 밖에서 한 합본만 재개할 때는 같은 build·검토 파일로 `merge-plan`을 다시 만들고, 그 계획의 `approval_identity`가 승인 때 배치 계획의 `merge_identity`와 같은지 대조한다. `approval_identity`는 후보·manifest·build 보고·합류 검토의 SHA, 목적지, 처분할 원본(남은 격리 + 이미 끝난 격리)과 남길 원본만 담고 진행 상태(입고 여부·끝난 격리)는 빼므로, 같으면 같은 승인의 남은 작업이다. 배치가 `supersedes`로 이름 댄 판정은 `merge-plan --supersedes`로 같이 준다.

```bash
PYTHONPATH=backend .venv/bin/python $Q merge-plan --build <build.json> --review <join_review.json> --output $M/merge_plan_<rid>.json
PYTHONPATH=backend .venv/bin/python $Q merge-apply --plan $M/merge_plan_<rid>.json --build <build.json> --review <join_review.json> --confirm-count <N> --confirm-plan-sha256 <SHA>
```

결과가 `needs_review`면 `problems`를 본다. 서재 합본 SHA, manifest로 다시 만든 바이트, Doctor를 따로 확인해 보고한다.

## 격리 정리(영구 삭제)

합본 원본처럼 승인 격리된 파일의 영구 삭제는 [격리 정리 절차](ai-review.md#격리-정리-절차-2단계)를 따른다(`queue` → `assess` → `plan --include-cleared` → 승인 → `apply`). 계획 전에 운영 DB 사본(backup API)으로 미리 볼 수 있다.

## 알려진 함정

- **문자열 경로(수정됨).** CLI는 DB 경로를 문자열로 넘긴다. `review_batch.apply_plan`(2026-12-04 `703c4a0`)과 격리 정리 `apply`·관리형 복원의 backup 경로(같은 날)가 문자열에서 멈췄고 고쳤다. 새 진입점은 시작에서 `Path`로 바꾸고, 회귀는 CLI처럼 문자열로 호출한다.
- **batch apply 뒤 index(수정됨).** `$B apply`가 house 사본을 격리·판정해도 `file_index.json`을 갱신하지 않아, 다음 원버튼이 snapshot을 버리고 house 전체를 스캔했다(약 40초 더, 2026-12-04). 이제 판정·격리·복원이 있던 apply는 끝에 index를 갱신하고 결과의 `index`(`index_updated`·`index_mode`)에 남긴다. 갱신이 실패하면 `index.warning`이 붙고, 변경은 그대로이며 다음 원버튼이 전체 스캔으로 맞춘다.
- **합본 채택은 격리 정리 계획을 낡게 한다.** `merge-apply`가 원본을 격리하고 보류 item을 합본으로 옮기므로, 그 전에 만든 격리 정리 계획은 `state changed since the plan was made`로 거부된다(삭제 0건). 합본을 먼저 채택하고 정리 계획을 만든다. 새 계획에는 방금 격리된 합본 원본이 증거 재증명을 거쳐 함께 들어오므로 그 수량으로 다시 승인받는다.
- **짧은 문장(`review-evidence-v2`).** 문장 포함률은 12자 미만 조각도 본문으로 센다(다른 쪽에 있는 짧은 조각은 증거가 못 되므로 고유 구간을 끊지 않고 누락으로도 세지 않는다). 짧은 대사만으로 된 장면도 고유 구간·덩어리로 나오고, `left_only.short_chars`가 그중 짧은 조각의 양이다. v1 산출물의 수치와 다르므로 섞어 쓰지 않는다.
- **경로.** 계획 파일에는 build·검토 경로가 고정된다. 실행 위치가 달라도 같은 파일을 가리키도록 `review_batch.py`에는 절대 경로(`$PWD/...`)를 넘긴다.
- **일시적인 두 번째 링크.** 동기화 서비스가 방금 서재에 들어간 파일에 잠깐 두 번째 링크를 둔다. Doctor는 `unsafe_file_link`로 본다. 스캔과 합본 채택은 링크가 하나가 될 때까지(최대 60초) 기다린 뒤 Doctor를 다시 돌린다. 계속 남으면 실제 하드 링크이니 멈추고 보고한다.
- **합성 회귀의 반복 문장.** 같은 틀의 문장을 숫자만 바꿔 만든 테스트 본문은 교정 판정이 교정으로 본다. 합본 테스트에는 서로 다른 틀의 문장을 쓴다.
- **읽기 실패 파일.** strict 디코딩이 안 되는 TXT(깨진 바이트 몇 개)도 합본 원본이 된다. 깨진 글자가 가장 적은 인코딩으로 읽고 build 보고에 `cp949+replace`처럼 고정하므로, 계획·반영·사후 재구성이 같은 방식으로 다시 읽는다. 깨진 글자는 원본마다 `replacement_chars`, 합본이 떠안는 수는 `candidate_replacement_chars`(배치 계획의 `merge_replacement_chars`)로 보인다. 가능하면 깨지지 않은 사본을 기준본으로 골라 깨진 구간이 겹치는 쪽에 남게 한다(겹치는 구간의 깨진 줄은 교정 차이로 포함 판정된다). 정상 사본이 고유 구간을 다 가지면 한 사본 정리가 낫다. 파일 첫머리의 BOM은 덩어리를 넣어도 첫 글자로 남고, 줄 번호(`removals`의 `held_lines` 등)는 BOM을 줄로 세지 않는다. 한 파일에 인코딩이 섞이면(UTF-8 본문 끝에 CP949 결말) 한 인코딩으로 읽은 쪽이 다른 부분을 대체 문자로 잃는다. 대체 문자가 많은 줄이 다른 인코딩으로 엄격하게 읽혀 대부분 한글이면 계획은 그 원본을 `recoverable_damaged_text`로 남기고, 영구 삭제도 `merge_recoverable_damaged_text`로 막는다(`merge_candidates.recoverable_damage`). 그 줄을 정상 사본에서 증명하거나 따로 살린 뒤에 정리한다.
