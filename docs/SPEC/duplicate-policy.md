# 중복·판본 판정

## 자동 처리와 사람 검토

일상 중복 검사는 기본 dry-run이다. 제목·작가·완결·크기만으로 영구 삭제하지 않는다. 현재 본문으로 확정한 중복은 actual run에서 복구 가능한 quarantine으로 보내고, 판단할 수 없는 판본 관계는 review/warning에 보류한다. 보류는 사람 대기가 아니라 AI 검토 대기다. 2단계에서 AI가 격리와 함께 판정하고, 사용자가 판정 목록을 한 번 승인하면 처리된다. 사람은 AI가 판정할 수 없다고 넘긴 관계만 본다([단계 모델](../operations/ai-review.md#운영-주기)). 영구 삭제는 [별도 운영 절차](../operations/review.md#격리와-영구-삭제)다.

흔한 최신화 중복의 자동 정리는 제품의 핵심 계약이다. 증명된 긴 판본의 채택을 모두 수동 검토로 돌리지 않는다. 예를 들어 같은 작품 `1-100`의 충분한 본문이 신규 `1-150`에 포함됨을 증명하면 긴 판본을 먼저 입고·채택하고 짧은 파일을 격리한다. 반대 입력이면 신규 짧은 파일을 격리한다.

## 증거와 우선순위

| 증거 | 결과와 경계 |
| --- | --- |
| 전체 raw SHA-256 동일 | exact quarantine. 서로 다른 core의 잘못 붙은 이름도 확인할 수 있음 |
| lossless TXT 정규화 SHA 동일 | `text_equivalent`, 강한 동일성 재검증 후 최종 quarantine |
| EPUB 내부 member 이름·해제 bytes 동일 | `epub_equivalent`, ZIP 재압축 차이 허용 |
| EPUB 전체 reading payload 동일 | OPF 읽기 구성·본문·이미지·CSS·navigation 등을 포함해 비교; 허용된 설명 metadata만 제외 |
| 엄격한 TXT 포함 증거 | 같은 단위·시작 좌표와 더 큰 끝 좌표, 정규화 접두 SHA 또는 고유 앵커 순서·간격 증명 뒤 긴 판본 채택 |
| TXT 순서형 본문 증거 | 아래의 95% 기준 또는 제한된 문자 보완 증거로 자동 격리 |
| `near_identical`, 불충분한 `contained_version`, `longer_unresolved` | 분류명만으로 중복 확정하지 않음; review/warning/report-only 또는 아래 제한된 현재 본문 재검증 |
| `decode_lossy`, `insufficient_text`, `metadata_only` | 읽기 실패·부족한 본문·metadata만으로 중복 확정하지 않음 |

강한 동일성 파일은 사람 큐 `suspected_duplicates`에 계속 두지 않고 `strong_equivalent_duplicates`의 최종 복구 가능 quarantine에 보낸다. `user_quarantine` journal과 `strong_equivalent_quarantine_count`를 사용하며 review queue 이동 수와 구분한다.

같은 core의 명시적 형제 권·서로 떨어진 분할 회차, 보호 파일, 서로 다른 managed work/variant, 하나의 입력과 여러 managed 대표의 동시 일치는 자동 처리하지 않는다. 좌표 없는 합본을 끼워 서로 다른 형제 권을 한 동일성 component로 연결하는 것도 pairwise 검사로 막는다. temp-only 집합은 [입고 뒤 exact 처리 조건](intake.md#대상과-충돌)을 따른다.

사람 판단은 모든 자동 격리 경계(exact·strong·포함·순서형)에서 다시 확인한다(`dedup_mutations.human_veto_reason`). 활성 `distinct_work`·`same_work_distinct_variant` decision(파일 쌍 또는 대표 variant)과, 같은 raw bytes에 대한 `user_selected_restore`(두 사본 모두 보존)가 있으면 자동 격리하지 않고 review에 남긴다. 같은 exact·strong 집합에 제3의 사본이 있어도 보존 판정이 걸린 집합을 그대로 둔다.

strong(`text_equivalent`·`epub_equivalent`) 관계는 auditor의 pairwise·component 검사(형제 권·분할 회차, 보호/대표 여러 개, `legacy_unresolved`)를 통과한 group 경로로만 자동 처분한다. 차단된 관계는 `blocked_strong_relations` 보고에만 남는다. 실행 직전에도 같은 형식, 같은 managed variant, keep이 `legacy_unresolved`가 아님, 좌표 호환을 다시 확인한다. 정규화 SHA가 같은 TXT는 좌표 관계가 있어도 `text_equivalent`로 유지한다(순서형 경로로 바꾸지 않는다). 순서형·포함 판정에서 여러 managed 대표와 동시에 맞는 입력도 자동 처리하지 않는다.

작가 누락은 정상 입력이다. 포함·순서형 판본 추론은 양쪽 작가가 모두 명시되고 충돌할 때만 차단한다(near-identical 큐 재검증 포함). 시각이 더 새롭거나 파일이 더 크다는 이유만으로 keep을 결정하지 않는다.

strict decode가 실패한 가벼운 legacy TXT는 제한된 lossless fallback을 사용할 수 있다. 원래 잘못된 byte를 surrogate escape 등으로 보존하고 별도 digest domain을 사용하므로 깨진 byte를 대체·삭제해 정상 Unicode와 같게 만들지 않는다. 손상·control 비율과 크기 한도를 통과한 전체 lossless equality만 강한 증거로 쓰며 fuzzy 비교에 넣지 않는다. 한도·BOM/encoding 처리는 `text_preview.py`가 기준이다.

## TXT 순서형 본문

후보는 정확히 같은 core와 명시된 좌표 관계를 함께 가져야 한다. 동일한 본편·외전 좌표는 같은 회차 범위로 보고, 본문이 95% 이상 순서대로 일치하면 정규화 본문이 작은 파일을 격리한다. 완전 중첩처럼 한쪽의 선언 범위가 명확히 넓으면 넓은 파일을 보존하고 작은 범위를 격리한다. 숫자 환산식으로 화와 권을 같게 만들지 않는다. 실제 본문 증거로만 확정한다.

자동 격리는 다음을 모두 요구한다.

1. 명시 작가·managed work/variant·사람 보존 관계가 충돌하지 않는다.
2. 버릴 본문은 최소 100,000자다.
3. NFC·공백 정규화 후 정확히 같은 줄의 글자 가중치 95% 이상이 남길 본문에서 같은 순서로 나타난다.
4. 64회를 넘는 반복 줄은 증거에서 빼되 분모에 남긴다. 비교 그래프는 500,000개 노드로 제한한다.
5. 연속 불일치는 본문의 약 2% 이내이며 짧은 구간에만 2,048자 최소 허용을 적용한다.
6. mutation 직전에 현재 fingerprint·identity와 같은 본문 증거를 다시 계산한다.

90% 이상 95% 미만 또는 긴 연속 개정 구간은 자동 처리하지 않고 보류한다(2단계 AI 검토 대상). 95%는 서로 다른 작품 사이의 일반 유사도 기준이 아니다. 남길 파일은 기본적으로 같은 좌표이면 정규화 본문이 더 긴 파일, 같은 길이면 기존 `choose_keep`의 완결·깔끔한 이름·안정 순서를 사용한다. 아래 사본 선택 증거가 반대 방향을 증명하면 그 방향을 사용한다. 한쪽의 선언 범위가 넓은 관계에서는 넓은 선언 범위를 우선하며, 본문 선택과 충돌하면 AI 검토로 남긴다.

줄 비교가 불충분하거나 그래프 한도를 넘은 경우만 `bounded_character_v1` 보완을 사용한다. 양쪽 최소 100,000자, 길이 차이 0.1% 이하, 양쪽에서 고유한 동일 줄 anchor가 본문 절반 이상이면서 최소 100,000자여야 한다. LIS로 anchor 순서를 잡고 작은 불일치 구간만 문자 비교한다. 양방향 99.9% 이상, 한 불일치 최대 256자와 구간·줄 수·누적 계산 예산을 모두 통과해야 한다. 구두점·깨진 문자·내부 BOM을 제거해 같게 만들지 않으며 미해결 구간은 통과시키지 않는다.

수치는 `backend/text_preview.py`가 기준이다. auditor와 실제 이동 직전 pinned descriptor가 같은 helper를 사용한다. 결과에는 normalized SHA, 일치량·최대 불일치·좌표 모드, ingest/quarantine operation ID와 `ordered_body_duplicates` 경로를 남긴다. 외전 범위가 재배치된 `side_aggregate_equivalent`, 화·권 교차인 `cross_unit_edition`, 좌표가 불명확한 관계는 본문이 높게 일치해도 자동 격리·warning 이동을 하지 않고 원래 경로와 report에 남긴다. 95% 미만의 동일 좌표 후보는 본문을 자동 폐기하지 않고 warning 검토 큐로 보낼 수 있다.

좌표 관계는 다음을 동일·포함으로 보지 않는다: 서로 다른 `부`(1부 vs 2부), 외전 단독 파일과 본편 범위, 좁은 쪽에만 있는 외전 범위(겹치지 않는 외전 포함), 화 단위 1-N이 아닌 상대와의 시즌 합계, 모호한 선언 범위의 시즌 합계(`dedup_episode_relation.py`).

권·회차 재검증은 auditor·입고 계획과 동일하게 `normalize_filename`을 적용한 현재 파일명으로 수행한다. 예를 들어 원본의 `1_11권` 표기가 계획에서 `1 11권`으로 해석됐어도 동일한 정규화 결과로 비교한다. 원본 파일 경로·identity·SHA·본문 검증은 그대로 유지하며, 이 정규화로 서로 다른 권이나 모호한 범위를 동일하다고 가정하지 않는다. 보류 검토 정리(`cleanup_pending_queue_strong_reviews`)와 준비 상태 집계의 방향 계획도 같은 정규화 이름으로 좌표 관계와 한쪽 좌표 미상 여부를 판단한다. 원본 표기만 보고 한쪽 미상으로 계획하면 재검증이 양쪽 좌표를 읽어 실행 전체를 중단시킨다.

### 관리형 큐·배포 사본의 제한된 재검증

현재 `apply_ordered_body_quarantine`에는 일반 ordered-body 후보 외에 과거 큐 관계를 수렴시키는 별도 경계가 있다. open review·현재 fingerprint·active run·manifest와 pinned 본문을 다시 확인하며 약한 분류나 제목 유사도 자체를 승인으로 사용하지 않는다.

- queue → house의 `near_identical/longer_unresolved`는 양쪽 모두 미관리·비보호·비대표·legacy 마커 없음이고, 호환 좌표 또는 제한된 한쪽 좌표 미상 조건에서 본문 양방향 95%를 증명해야 한다. 현재 본문이 임계 미만이면 그대로 수동 검토다. near-identical의 제목 주석 포함 예외도 같은 좌표·선호 방향 없음·최소 core 길이와 포함 관계에 묶인다.
- house → house near-identical은 날짜 배포 suffix가 버릴 쪽에만 있고, 양쪽 완결·같은 좌표·길이 차이 1% 이하·양방향 본문 99% 이상인 미관리 파일에 한정한다. 개정/외전/특전/성인판 등의 명시 판본, 보호·대표·legacy 마커는 제외한다. suffix 없는 일반 near 관계로 확대하지 않는다.
- 서로 다른 core의 일반 fuzzy 결과는 ordered-body에 넣지 않는다. `classify_loose_title_upgrade_relation`이 정의한 닫힌 표기·시즌/범위 관계만 별도 후보로 허용하며 본문과 이동 방향을 다시 증명한다.
- loose legacy 마커 사본은 non-managed·비보호·비대표 discard일 때만 현재 본문으로 정리할 수 있다. 마커 사본을 keep으로 쓰거나 P/D를 사람 승인으로 해석하지 않는다.

이 예외는 `dedup_mutations.py`의 endpoint/좌표·본문 조건과 `public_tests/test_strong_review_convergence_1_4_17.py`가 기준이다. 일반 95% 후보·작가 정책을 모든 큐 복구에 그대로 확장하거나, 이 예외를 전역 fuzzy 자동 격리로 확대하지 않는다.

## EPUB 읽기 증거와 약한 문맥

전체 reading payload는 같은 작품 후보·명시 작가 충돌 없음·모호하지 않은 입력에서 비교한다. 1.5.4에서는 읽기 구성과 리소스까지 동일한 payload가 잘못 적힌 회차 범위보다 우선한다. 이 예외를 spine text만 같은 파일이나 리소스가 다른 판본에 적용하지 않는다. 형제 권·관리/보호 경계도 유지한다.

spine text 보완은 같은 core·선언 좌표와 명시 작가 호환, 공백 정규화 visible text 50,000자 이상 동일, 안정 identifier 하나 이상 겹침을 요구하며 mutation 직전에 다시 확인한다. chapter 경계만 다르고 연속 본문과 identifier가 같아도 framed digest가 다르면 `epub_package_variant`다. 자동 격리나 큰 파일 우선 선택을 하지 않는다. temp package는 기존 house 사본을 보존한 채 warning, house-house는 DB review로 남긴다.

`epub_review_context.py`는 명확하게 다른 권·본편/외전·after/extra·겹치지 않는 외전 번호를 약한 `metadata_only`에서 구별한다. `.01권`과 소수 권을 구분하며, 숫자 전용 파일은 OPF 제목이 바로 위 작품 폴더와 일치할 때만 문맥을 사용한다. 누락된 부·권을 충돌로 단정하지 않고, 일반 보관 폴더 이름만으로 다른 작품을 증명하지 않는다. OPF 제목 증거는 현재 path/fingerprint와 연결돼야 한다. 강한 내용 증거를 먼저 평가하며 전역 normalizer를 바꾸지 않는다.

구조 읽기 실패·stale·압축/해제 제한과 I/O budget을 유지한다. 손상 OPF 파싱은 해당 쌍의 오류 증거로 처리해 다른 정상 쌍을 불필요하게 중단하지 않는다. ZIP의 정규화 후 동일 member 이름은 모든 해제 bytes가 같을 때만 접는다. 물리 개수·총 해제 크기와 동일성 읽기는 한도에 포함하며 서로 다른 bytes는 오류다.

신규 temp 단독 EPUB 구조 오류는 다른 감사가 완전히 끝난 뒤 같은 제한으로 오류·identity·manifest를 재검증해 `warning/epub_analysis_errors`로 journal 보류할 수 있다. house 오류·재검증 불일치·다른 중단 사유는 전체 actual을 차단한다. 일상 20 GiB 감사가 resource-only로 중단되면 actual의 mutation 전에 cache를 이어 64 GiB·파일당 정밀 후보 128쌍으로 한 번 재기준한다. dry-run과 외부 주입 report에는 적용하지 않는다.

정밀 후보 수 제한으로 보류된 쌍이 같은 감사 호출의 후속 ordered-body 검사에서 충분한 근거로 해소되면, 그 쌍 때문에 `deep_check_deferred`를 남기지 않는다. 실제 보류된 결과가 남거나 이전 호출·다른 단계에 중단 사유가 있으면 계속 미완료로 처리한다. 읽기 예산·후보 수 제한과 `completed` 게이트를 우회하지 않는다.

## 리뷰 수명주기와 집합 처리

- 현재 pair에 더 강한 증거가 생기면 기존 open review ID·state를 가능한 한 보존해 classification/evidence를 갱신한다.
- writable auditor는 inactive/stale fingerprint, 명확히 다른 EPUB 문맥, 다른 core의 decode 실패, 같은 unordered pair의 약한 중복 review만 provenance를 남겨 supersede한다.
- 방문하지 않은 현재 review는 `coverage_limited=true`에서도 닫지 않는다. 실제 queue path가 있는 review는 파일 처분 없이 자동 종료하지 않는다(auditor의 supersede는 `unqueued_only`).
- review 갱신은 auditor 출력만 바꾸고 review 단위 기록(`ai_review_assessment`)은 보존한다. 순서형 격리의 `copy_selection_revalidated` 기록도 격리 직후의 현재 행에 합친다.
- 약한 `metadata_only` EPUB 억제는 같은 종류의 서로소 좌표(다른 권·다른 부·겹치지 않는 범위)만 쓴다. 합본과 그 권, 범위와 그 구성원, 본편과 권, `외전 포함`, 세 자리 숫자 이름, `(본편+외전)`은 검토로 남긴다.
- strong component를 먼저 최종 대표로 축약한 뒤 weak relation endpoint를 다시 연결하고 원 review/pair와 최종 pair를 기록한다.
- `queueable` house cleanup은 현재 strong을 최종 quarantine할 수 있다. `all-pending`은 사람 inbox 확장 scope이며 strong도 `house_human_review`로만 보낸다. 두 scope의 좌표·variant·보호 경계는 같다.
- queue 내부 raw-exact는 정확히 두 사본이고 외부 관계가 보존본에 모두 중복될 때만 하나를 격리한다. 비대칭·stale 관계는 남긴다.

감사 `completed=true`는 설정한 bounded 검사를 완료했다는 뜻이다. `coverage_limited`, `coverage_reasons`, `stop_reasons`, `input_changes`를 함께 봐야 하며 전수 의미 검증이나 모든 중복 탐지를 보장하지 않는다.

## 사후 감사·사본 선택 개선

기존 95%와 형제 권/부·다른 형식·대표·사람 보존 경계를 유지한다. `copy_selection.py`는 동일성 판정 후 양방향 본문 증거와 보관본 선택을 분리한다. 기본 글자 수 우선보다 좁게 증명할 수 있는 반복·누락 관계를 반영하고, 서사 가치와 원문 구간 배치가 필요한 결과는 `ai_review` 또는 `ai_review_merge`로 남긴다. AI 직접 검토 요청은 [운영 매뉴얼](../operations/ai-review.md)을 따른다.

### 현재 적용한 결정적 증거

- 동일한 ordered-line 정렬에서 양방향 95% 증거, NFC·공백 정규화 문자 위치, 내부 차이·말미 추가 후보, 회차 표지 수와 반복/작업자 UI 분량을 계산한다. 이 위치를 원문 삽입 좌표로 사용하지 않는다.
- 가까운 공통 문장으로 나뉜 차이는 512자 미만 조각도 모은 뒤, 일치한 문장을 제외한 차이 분량으로 중요한 구간인지 판단한다. 해당 구간은 양쪽 전체 본문에서 검색해 반복·재배치와 구별한다.
- 큰 한쪽 차이와 충분한 고유 공통 앞뒤 문맥을 확인했을 때, 반대쪽 추가분이 정확 반복·한정된 UI 구조뿐이면 실제 구간을 가진 사본을 우선할 수 있다. 더 짧은 사본을 남겨도 이동 방향의 기존 95% 증명은 요구한다. 선언 범위와 충돌하면 자동 교체하지 않는다.
- 버릴 쪽에만 있는 고유 본문(2,048자 이상 또는 회차 하나: 말미 추가·중간 누락 후보·개정·남은 사본 없는 자기 반복)이 있으면 분류·좌표 모드와 관계없이 자동 격리하지 않는다(`copy_selection.UNIQUE_MATERIAL_KINDS`). 2단계 자동 정리도 같은 근거가 기록된 격리본을 `discard_unique_material`로 AI에 보낸다.
- 동일성 기준 미만이라 사본 선택이 진단(`copy_selection_diagnostic`)으로만 남은 쌍도, AI·합본 검토를 요구하거나 house 사본을 선호하면 house 사본을 warning으로 보내지 않는다. 이때는 신규 사본을 warning 검토 큐로 보낸다. 포함 업그레이드 방향 계산도 같은 진단을 존중한다.
- 접두가 다른 포함 업그레이드도 짧은 쪽의 고유 본문을 막고, 이동 직전 사본 선택을 review의 `copy_selection_revalidated`와 격리 commit 근거로 남긴다. 좌표 재검증은 `normalize_filename`을 적용한 이름으로 한다.
- 같은 쌍의 열린 review가 여럿이면 `exact_bytes`·`manual_review`가 자동 관계보다 우선하고, 목록에 없는 분류도 `metadata_only` 같은 약한 진단에 밀리지 않는다.
- house 파일을 검토 큐로 옮기는 `house_review_move`는 대표·관리 판본 파일을 거부한다. 순서형 격리의 commit 근거는 실행 직전 고정한 역방향 본문 증명을 역방향 coverage로 남긴다.
- 본문 읽기(`analyze_text_file`·`read_text_edges`)와 temp 스캔은 symlink를 따라가지 않으며, index의 절대경로·`..` 항목은 house 밖으로 나가지 않는다.
- 강한 동일 본문 격리는 계획 단계와 같은 좌표 예외(교차 단위·합산 접미 관계, EPUB spine 본문 증명)를 인정하고, 관리 판본 멤버는 같은 판본의 대표를 남길 때만 격리한다. 일회성 house 정리 계획은 이 규칙을 넘는 관리 멤버 쌍과 fingerprint가 없는 쌍을 계획에 넣지 않는다. 시즌 합계·합산 접미 같은 특수 좌표도 외전 단독 파일을 본편의 부분으로 보지 않고, 넓은 쪽이 좁은 쪽의 외전 범위를 덮을 때만 방향을 정한다. 사람이 둘 다 남긴 정확 중복(`human_decision_veto`)은 격리·변경 건수에 넣지 않는다. 본문·해시·미리보기 읽기는 symlink를 열지 않는다.
- 다중 대표 충돌로 보류한 입력은 포함·순서형 선택기에서도 자동 처리하지 않는다. 일회성 house 정리는 집합을 합치기 전에 모든 교차 쌍의 사람 보존 판정·형제 권 좌표를 확인하고, `all-pending`에서는 실제 호출할 `house_review_move` 규칙으로 계획한다. 특수 좌표(합산 접미·시즌 합계)도 다른 부는 관계가 없고, 넓은 쪽이 본편과 외전 범위를 모두 덮을 때만 방향을 정한다. 정규화 동일 TXT의 기존 순서형 캐시 결과는 쓰기 가능한 감사와 읽기 전용 계획 모두 `text_equivalent`로 읽는다. 권 토큰이 여러 개면(`04.5권 05권`) 권 좌표와 보유 범위를 정하지 않는다(`[[...]]` 안의 권은 제외). 폴더 격리 복구는 각 항목 파일이 남아 있고 크기·SHA가 같을 때만 확정한다.
- 일회성 house 정리 계획은 현재 fingerprint와 맞는 review만 쓰고, 같은 이름의 사본은 크기가 같을 때만 얕은 경로를 고르며 그 밖에는 완결성 규칙을 따른다. auditor 의심 그룹의 house 이동 대상에서 관리 판본 멤버를 뺀다. queue 정확 중복 정리는 실행이 거부할 쌍(symlink·관리 관계·좌표 충돌)을 미리 건너뛴다. auditor의 두 번째 후보 단계도 `--max-candidate-files` 한도를 따르며, recall sweep은 후보 분석과 같은 anchor 설정을 쓰고 짧은 파일을 미완료로 세지 않는다.
- 반복·재배치 검색은 구분선과 회차 번호만 있는 줄을 뺀 본문끼리 비교한다. `1.`로 시작하는 문장과 회차 번호 뒤에 붙은 제목·본문은 비교에 포함한다.
- 중간 누락 후보와 반대편의 후속 내용이 함께 있거나 양쪽에 중요한 비반복 차이가 있으면(사본 선택 `ai_review`·`ai_review_merge`) 어느 쪽도 격리하지 않고 AI 검토로 남긴다. 서재 사본은 제자리에 두고, temp의 신규 사본은 그 관계로 warning 검토 큐에 보류한다(2026-12-04부터, 전에는 temp에 그대로 두어 입고도 2단계도 닿지 않았다). 2단계가 결정·버림·합본으로 처리한다. temp끼리의 이런 쌍은 아직 둘 다 temp에 두고 입고를 건너뛴다. 작은 고유 문장이나 일부 수정은 기존 95% 기준으로 처리한다.
- 비교 그래프·전체 문자·검색량 한도는 `text_preview.py`와 `copy_selection.py`가 기준이다. 선택 근거를 충분히 비교하지 못한 결과는 `coverage_limited`로 기록한다. 기존 엄격한 문자 보완 증거는 유지한다.
- auditor뿐 아니라 `apply_ordered_body_quarantine`과 접두 동일이 아닌 `apply_contained_upgrade`가 이동 직전 pinned descriptor에서 같은 선택 근거를 다시 확인한다. 선택 이유·양쪽 raw SHA·파일 ID·입고/격리 operation 계보는 review evidence와 실행 결과에 기록하며 사람 decision을 만들지 않는다.

### 제목 독립 후보 회수와 캐시

`content_recall.py`는 정상 strict TXT를 원래 읽는 streaming pass에서 내용에 따라 정해지는 64자 창의 작은 SHA 스케치를 만든다. 희귀한 서로 다른 signature가 3개 이상이고 양쪽 본문에서 충분히 떨어져 있어야 추가 후보가 된다. 많은 문서에 나타나는 공통 signature, 초반에만 몰린 일치는 제외한다. 이 후보는 동일성 증거·alias·격리 승인과 구별하며, 기존 제목/좌표 계약을 통과하지 못한 약한 쌍은 원본을 유지하는 검토 결과로만 남긴다.

제목 사유 없이 스케치로만 생긴 후보에만 `title_independent_candidate_only`를 붙인다. 본문이 `different`·`boilerplate_only`로 증명됐거나 명시 형제 권이면 검토로 승격하지 않는다. 순서형 비교가 그래프 한도·읽기 실패로 끝나면 검사 완료로 기록하지 않아 다음 실행이 다시 시도한다.

새 fingerprint의 선택적 metadata에 스케치를 보관하되 기존 fingerprint를 다시 쓰거나 전체 정규화·인코딩 정책을 바꾸지 않는다. 새 pair 정책 버전으로 기존 쌍 판정만 무효화한다. 과거 지문에 스케치가 없으면 누락 수를 보고한다. `--content-recall-sweep`은 현재 읽기·파일 한도 안에서 정상 TXT 스케치를 추가 수집하는 명시 옵션이며 과거 지문은 불변으로 둔다. 표본·예산 종료를 전 서재 recall 완료로 보고하지 않는다. 읽기 전용 운영 감사에서는 운영 DB 대신 snapshot과 [AI 검토 운영](../operations/ai-review.md)을 따른다.

### 채택한 계약과 AI 역할

| 개선 | 채택한 계약 |
| --- | --- |
| 동일성과 keep 선택 분리 | 동일성 통과 뒤 house/queue 위치에 고정하지 않고 실제 후속 본편·외전·결말, 중간 누락과 읽기 품질을 비교한다. 작은 고유 문장만으로 두 부 보관이나 병합을 강제하지 않는다. |
| 실제 완전성 증거 | 회차 표지, 양방향 정확 공통 구간·순서·중간 차이, 실제 종결부의 복수 anchor와 그 뒤 추가분을 저장한다. 파일명 숫자·bytes·mtime만으로 최신판을 결정하지 않는다. |
| 상보적 누락 복구 | 후속 내용이 더 많지만 실질적인 중간 서사가 빠진 사본은 두 원본을 임시 보존하고 AI가 원문 구간 복구 계획을 만든다. 개작·반복·재배치와 구별한 뒤 계획하며, 단순 exact 불일치는 누락 증명이 아니다. |
| 반복·비본문 분량 구별 | 확인된 반복 블록과 사이트 메뉴·가입 안내·작업자 표식을 선택용 지표로 분리한다. 후기·외전·에필로그를 이름만 보고 제거하거나 원본을 고쳐 쓰지 않는다. |
| 제목 독립 후보 회수 | 정규화 digest와 희귀·분산 본문 signature를 기존 후보와 합류시킨다. 공통 광고·인용·체험판·다른 작품 혼입을 확인하며 후보 일치를 자동 처분이나 alias 등록으로 승격하지 않는다. |
| 선택 근거와 계보 | 당시/현재 SHA와 후속 keep 교체, 방법·설정·코드 버전, 실제 읽은 구간, 비교·의미 검토·실행 상태를 구별해 기록한다. AI 의견을 사람 decision으로 쓰지 않는다. |

스크립트는 identity/SHA, 전체 정규화 일치·포함, 정확 공통 구간, 회차·반복·누락 후보와 계보를 재현한다. 추가분의 서사적 성격, 개작·별도 작품과 양쪽 독서 가치는 AI가 확인한다. 감사의 정렬 일치량은 하한이며 부호를 제거한 보조 진단도 기존 95% 점수를 대신하지 않는다. 예산·디코딩 실패나 미검토는 정상 비교·누락 없음으로 처리하지 않는다.

AI 합본은 **기존 원문 구간의 선택과 배치**만 허용한다. 연결 문장 생성·의역·요약·문장 혼합으로 새 판본을 만들지 않는다. 양쪽 현재 SHA·인코딩, 원문 half-open 구간·순서·앞뒤 anchor·선택 이유와 후보 전체의 출처를 남긴다. 원문·NFC/공백 정규화·부호 제거 진단 좌표를 구별하고, 원문 역매핑을 원 구간과 다시 대조한다. 후보의 중간/마지막 회차·외전·중복·작품 경계를 검증하기 전 원본을 유지한다. 실제 채택·교체는 기존 root lock·backup·manifest·journal·Doctor/index 경로를 따른다.

구현 인수에는 후속 회차와 중간 누락, 반복·재배치, 종결부 한 글자 수정, 더 긴 대체 문단, 공통 첫 탐침 뒤 고유 본문, 대용량 중간 삭제와 줄바꿈 변경을 포함한다. 형제 권/부·다른 형식·사람 보존·대표, 광고와 실제 외전, 다른 작품 혼입, stale SHA·중단/재개·원문 좌표 역매핑 반례도 확인한다. 검토 절차와 근거 관리 방식은 [AI 직접 검토 운영](../operations/ai-review.md)에 있다.

## 코드와 검증

후보·cache·판정은 `backend/duplicate_auditor.py`, TXT 증거는 `backend/text_preview.py`, 좌표는 `backend/dedup_episode_relation.py`·`backend/volume_policy.py`, 이동 직전 증거는 `backend/dedup_mutations.py`가 소유한다.

정책 변경 시 관련 회귀를 함께 확인한다: `public_tests/test_contained_version_upgrade.py`, `test_ordered_body_dedup_1_4_1.py`, `test_legacy_exact_cleanup.py`, `test_epub_duplicate_audit.py`, `test_epub_spine_policy_1_4_12.py`, `test_strong_equivalent_autocleanup_1_4_2.py`, `test_review_noise.py`. 자동/수동 경계를 바꾸는 이유와 남은 실제 인수는 이 사양과 TODO에 남긴다.
