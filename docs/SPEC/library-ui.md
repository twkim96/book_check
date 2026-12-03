# 도서 관리 화면

## 화면과 조회

독립 Flask/Waitress 서버가 React 화면을 제공한다. 기본 주소·시작 방법은 [개발 안내](../development/setup.md), 요청 경계·endpoint는 [로컬 API](../integrations/library-api.md)에 있다.

| 화면 | 역할 |
| --- | --- |
| 대시보드 | DB·입고 대기·검토·metadata 미확인·최근 실패와 운영 원버튼 |
| `/services` | 대상 건수·읽기/쓰기 범위·preflight·실행 불가 이유·최근 job |
| `/catalog` | 작품·파일·폴더·격리 탐색과 상세 확인 |
| `/review/queue` | 사람 검토·AI 검토·보존·전체 이력. 읽기 전용이며 항목마다 처분 화면으로 연결(관계 쌍 → 두 파일 비교, 한쪽 파일 → 파일 검사, DB 밖 큐 파일 → 격리 보관함 검색) |
| `/review/titles` | 제목 교정 preview·plan·apply |
| `/review/volumes` | 시리즈 자동 가능·검토 필요·이미 한 폴더·제외와 구성/결과 트리 |
| `/jobs`와 `/jobs/<job_id>` | persistent 작업 상태·event·결과·원본 log |
| `/reports/dedup` | 과거 TXT와 새 구조화 JSON 보고서 조회·검색·내보내기 |
| `/settings` | 색상·사용자 프리셋 |

파일 목록은 활성/비활성·house/temp/queue, 좌표, work/variant, fingerprint·review·decision·operation을 보여준다. 폴더 목록은 DB projection을 사용하고 상세에서만 실제 도서·미등록 부속 파일을 구분한다. 목록 행은 대표 제목 3개와 전체 수(`외 N개`)만 받는다. 작품·검토 큐·제목/분권 검토·보고서·파일/폴더/격리 목록은 가장 최근 요청의 응답만 반영하고, 새 응답을 기다리는 동안 기존 목록을 흐리게 두고 클릭을 막으며 "갱신 중"을 표시한다(`aria-busy`). 검토 큐의 표시 범위는 실제로 받은 페이지 기준이고, 실패한 페이지를 다시 누르면 재요청한다. 격리는 committed journal과 실제 inventory를 대조해 보관·누락·미추적·삭제 이력을 구별한다. 퇴역 가상 경로와 이미 해소된 과거 destination을 현재 격리 파일로 세지 않는다. 기본은 실제 보관이며 삭제 이력은 명시 선택한다.

목록은 SQLite read model의 페이지 조회를 사용한다. 폴더 projection은 DB·WAL이 그대로이면 5분 동안 재사용하고 "실제 상태 갱신"에서 새로 계산하며, 실제 walk에는 상한이 있다. 분권 목록은 케이스 요약만 받고 구성 파일 목록은 "구성 보기"를 열 때 단건으로 읽는다. 대시보드의 file index 집계는 index 파일이 바뀔 때만 다시 읽는다. 대시보드 기본 통계와 서비스 preview는 독립 표시하며 화면을 열 때마다 full integrity/house identity를 재검사하지 않는다. DB만 읽는 상태 값(경량 Doctor와 분석된 house 파일 수, 대시보드 집계, Folderling 검토 수, 일반 도서 preview)은 DB·WAL 파일 identity가 그대로이면 최대 30초 재사용한다. 대시보드와 서비스 화면이 함께 열리면 경량 Doctor를 한 번만 계산한다. 서비스 실행 시작은 이 재사용 값 대신 새로 계산한다. 파일 목록의 열린 사람 검토 수와 표본은 열린 검토를 한 번 읽어 채우고, 두 파일 비교는 한 연결에서 두 파일과 가능한 작업만 읽는다. 플랫폼 preview는 15초 동안 공유하고, 그 뒤 5분 안의 값은 즉시 보여주며 백그라운드에서 한 번 다시 계산한다. 갱신이 실패하면 15초 쉬고 다시 시도한다. 어떤 job이든 새로 끝나면(Folderling·제목 교정·관리 작업 포함) 캐시를 버리고, 계산 도중 무효화되면 그 결과는 캐시하지 않는다. 플랫폼 서비스 실행 시작은 새로 계산한 대상 수로 판단하며 실제 mutation preflight와 사후 Doctor는 유지한다.

## 관계 판정과 격리

두 파일 비교는 core·작가·좌표·크기·raw/normalized SHA·기존 근거를 나란히 보여준다. 일반 관계 모달은 기본값 없이 `same_work_distinct_variant` 또는 `distinct_work`를 명시 선택한다. `same_content`는 전문·CLI 계약으로 유지하고 일반 모달에서는 숨긴다. 비교 화면은 사용자 승인 격리를 안내한다. 현재 fingerprint·identity·plan SHA를 확인하고 이전 decision을 supersedes 이력으로 보존한다. 공유되지 않은 최초 관계만 취소할 수 있다.

사용자 승인 격리는 자동 동일성 판단과 별개이며 preview·backup·manifest·copy-verify-consume journal을 거친다. 대체 대표는 활성 managed 파일로 제한하며 적격 대표가 없으면 variant/work 퇴역 영향을 표시한다. fingerprint 없는 파일은 backup 이후 필요한 증거를 준비한다. 복원은 distinct 관계와 현재 증거를 확인하고 계획한 빈 목적지에만 적용한다. ctime을 제외한 identity와 device 차이 검증은 [상태 계약](state-and-index.md#identity와-ctime-보정)을 따른다.

영구 삭제에는 선택 수량·용량과 별도 실행 확인이 필요하며 자동 날짜 삭제는 제공하지 않는다. 확인용 plan SHA는 항목별 격리 파일의 경로·identity·SHA와 안전을 증명하는 keep 경로·identity·SHA를 묶는다. 보호 파일은 차단하고, 실행 직전 파일이 계획과 다르면 중단하며, 삭제 뒤 Doctor 이슈가 있으면 job을 `needs_review`로 남긴다.

복원 목적지는 symlink를 풀기 전 경로로 점유를 확인한다(끊어진 링크 포함, 상위 폴더 symlink 차단). 비활성 행이 그 경로를 아직 소유하면 `destination_path_registered`로 막는다. 교체 미리보기에서 reference를 읽지 못하면 예외가 아니라 차단 사유다. 사람 관계 저장은 같은 쌍의 열린 auditor review가 있으면 그 review에 결정한다. [검토·삭제 운영](../operations/review.md)이 조건과 CLI 절차의 원본이다.

## 파일·폴더와 작품 관리

일반 이름·위치 정리는 현재 분석 core/readable/query/작가/좌표가 동일할 때 기존 file ID와 관계를 유지한다. 공식 제목 확인으로 검색 제목만 교정하는 경우와 core가 바뀌는 경우는 [제목 교정](titles-and-series.md#제목-교정과-재입고)의 조건을 따른다.

관리 폴더를 생성하거나 현재 폴더를 `primary/edition/auxiliary`로 등록할 수 있다. 폴더 이동·전체 격리는 DB 도서·JPG/ZIP 등 부속 파일·빈 하위 폴더를 group으로 묶는다. symlink·root 밖 목적지·기존 목적지·stale·다른 작품 혼재를 차단하고 자동 suffix나 덮어쓰기를 하지 않는다. 전체 격리는 `user_approved_folder_discard` 아래에 보존한다. 격리 미리보기의 관계 영향은 실제 동작대로 "대표 해제 · 판본/작품에 남는 파일 없음"으로 표시한다(판본·작품 행은 복원을 위해 활성으로 남는다). 대기열에 넣은 관리 작업은 화면마다 같은 규칙으로 끝까지 따라간다. `succeeded`와 재확인 실패가 아닌 `needs_review`는 변경이 적용된 것으로 보고 목록을 다시 읽으며, 후자는 재확인 필요 안내를 함께 표시한다. 실패·중단·취소와 `reconfirmation_required`는 변경 없음으로 오류를 표시한다. 폴더 정리는 상세에서 새로 읽은 관리 폴더 ID로 연다. 관리 폴더 생성·등록은 활성 작품에만 허용하고, 어떤 상태로든 등록된 경로(퇴역 폴더 포함)로 등록·이동하지 않는다. 기존 폴더 등록은 실행 직전 도서·하위 폴더를 계획과 actual manifest로 다시 대조한다. 사용자 승인 격리 미리보기는 같은 variant의 모든 활성 멤버(큐·temp 포함)를 세고, 지문 없는 파일도 identity를 계획 SHA에 넣는다. 활성 alias가 경로로 쓰는 폴더는 격리를 막는다(퇴역하면 Doctor `alias_route_invalid`가 모든 관리 변경을 막기 때문). 격리 직전 lock 안에서 도서마다 SHA를 계산해 journal과 2단계 근거에 남기고, 자식 operation을 group에 연결한다. 중간 DB 실패는 group 복구로 되돌린다. 폴더 이동 group이 `failed`·`stale`로 닫히면 자식 journal도 함께 닫힌다.

작품 merge는 bytes 이동 없이 variant·폴더·alias를 이전하고 source work를 retired 이력으로 보존한다. primary가 충돌하면 유지 work의 primary를 남기고 source는 edition으로 바꾼다. split은 선택 variant와 폴더가 양방향으로 맞아야 하며 같은 폴더에 미선택 variant가 남으면 먼저 물리 폴더를 나눠야 한다. 제목 교정·자동 제목 정리는 물리 검토 큐 파일이 기다리는 열린 review가 걸린 파일을 재입고하지 않는다(`open_queue_review`). `[[.이름]]`처럼 점으로 시작하는 결과 이름도 거부한다. 제목 교정 일괄 실행은 계획 확인 시점의 변경 목록만 보내고, 실행 오류는 확인 창 안에 표시한다. 재확인이 실패하면 이전 미리보기·계획을 지워 실행할 수 없게 한다. 현재 관계에 모순된 과거 active decision은 삭제하지 않고 퇴역시키며 preview SHA에 퇴역 목록을 포함한다. 병합·분리 미리보기는 퇴역할 판단의 수와 ID·판정·판본 쌍을 보여준다.

활성 alias는 한 이름이 한 work만 가리킨다. 교체는 현재 alias ID를 명시하고 이력을 남긴다. Folderling은 정확히 일치한 사람 alias 목적지를 자동 분권 추정보다 우선하되 서로 다른 work alias가 동시에 맞으면 `route_conflict`다. 신규 파일별 variant/대표를 만들며 파일명 충돌은 자동 우회하지 않는다.

UI는 숫자 ID 직접 입력 대신 작품 검색·폴더 추천을 사용한다. 파일 탐색기는 `?tab=files&compare=<id>,<id>`와 `&inspect=<id>`로 비교·검사 창을 바로 열고, 연 뒤에는 URL에서 그 값을 지운다. 작업·단계·검토 상태와 검토 분류는 한국어로 표시하고 모르는 코드는 원문을 보인다. 시각은 모두 브라우저 현지 시각으로 표시하며, 시간대가 없는 SQLite `CURRENT_TIMESTAMP` 값은 UTC로 해석한다. 화면은 데스크톱 전용으로 최소 폭 900px이고 1180px 이하에서 카드 줄을 2열로 접으며, 넓은 표는 자기 영역 안에서 가로 스크롤한다. 키보드 포커스는 항상 테두리로 표시한다.

모달은 열린 순서대로 쌓이며 Esc는 맨 위 모달만 닫는다. 요청 처리 중에는 Esc·바깥 클릭·닫기 버튼으로 닫히지 않고, 계획을 만들었거나 사용자가 입력을 바꾼 모달은 바깥 클릭으로 닫히지 않는다(닫기 버튼·Esc는 허용). 제목 교정의 새 파일명 입력은 현재 페이지에만 있으므로 페이지·검색·필터·정렬을 바꾸거나 앱 안 링크(사이드바·작업 이력)로 이동하거나 창을 떠나기 전에 확인한다. 브라우저 뒤로 가기는 확인하지 않는다(BrowserRouter에 이동 차단 기능이 없음). 폴더 상세 빠른 제목 교정도 기존 TitleCorrectionProvider를 호출해 규칙을 복제하지 않는다.

## Job 대기와 전체 진행도

같은 서버의 변경 job은 하나의 worker가 직렬 실행한다. HTTP에서 바로 쓰는 일반 도서 검토(`/api/general-books/review·recheck`)는 실행 중인 job이 있거나 root lock이 잡혀 있으면 `job_active`(409)로 거부한다. 관리 변경 뒤 index 갱신은 root lock 안에서 하며, 프로젝트 표준 index일 때 확장용 사본도 갱신한다. 갱신이 실패하거나 사후 Doctor 이슈가 있으면 job은 `needs_review`다. 서버 종료 시 실행 중인 job만 마치고 대기 job은 시작하지 않으며(다음 기동 때 interrupted), 그 뒤에 WAL 감시와 읽기 연결을 닫는다. Folderling 준비 상태는 검토 처리함(`review_actions/house·delete`) 파일도 대상으로 센다. UI 관리 작업은 preview의 intent/plan을 대기열에 넣고 실행 시 현재 상태를 다시 확인한다. 같은 활성 intent는 중복 등록하지 않는다. stale 계획은 자동 실행하지 않고 `needs_review`로 남긴다(`… is blocked:`·`changed after confirmation/approval/preview` 재확인 실패 포함). 플랫폼 서비스가 조회 오류(`error`)를 남기면 성공 대신 `needs_review`다(같은 오류를 두 집계에서 한 번만 센다). 관리 변경 뒤 index 갱신이 실패하면 job은 `needs_review`이고, 종료 상태를 기록한 뒤의 로그 쓰기 실패는 job을 실패로 바꾸지 않는다. job 상태 기록은 fsync하고, 로그·이벤트를 쓰지 못해도 종료 상태는 기록한다. queued만 취소할 수 있다. 서비스 원버튼은 다른 실행이 있을 때 기존 exclusive 차단을 유지한다.

상태·JSONL event·raw log는 서버 재시작 뒤에도 남는다. 작업 이력 목록은 결과 본문 없는 요약을 받아 대기·실행 중 작업이 있을 때만 1.5초, 그 밖에는 15초 간격으로 갱신하고, 숨겨진 탭에서는 작업 목록·상세 모두 갱신하지 않는다. 작업 상세는 이전 갱신이 끝나기 전에는 다음 갱신을 보내지 않고, 다른 작업으로 이동하면 이전 작업의 늦은 응답을 버린다. 서버는 job 파일의 파싱 결과를 파일 stat 기준으로 재사용해 목록 조회마다 전체 JSON을 다시 읽지 않는다. interrupted Folderling과 actual-run 연결은 [입고 사양](intake.md#완료실패중단)의 증거를 따른다. 대기열 UI의 실제 인수는 [TODO](../TODO.md#실제-환경-인수)에 남는다.

전체 진행은 [입고의 6개 구간](intake.md#실행-흐름과-승인)과 세부 수량을 구분한다. 하위 100%나 resource 재검사를 전체 완료로 표시하지 않으며 실패·중단·재확인·event 누락도 구별한다.

## 보고서와 테마

새 dedup은 schema-versioned JSON만 원본으로 저장하고 TXT는 메모리에서 내보낸다. 과거 TXT는 그대로 읽는다. 기본 목록은 파일명/mtime 페이지를 먼저 고르고 해당 summary만 제한 읽기한다. dedup report와 전체 job의 Doctor·backup·index·fatal event는 구분한다.

배경·주요 글자·포인트 색에서 panel·border·상태·timeline 색을 파생한다. 사용자 프리셋과 appearance는 브라우저 cache와 Git 제외 runtime JSON에 저장하며 내장 프리셋은 삭제하지 않는다.

## 코드와 회귀

`backend/library_server.py`, `library_jobs.py`, `library_services.py`, `library_explorer.py`, `library_management.py`, `library_organize.py`, `library_work_management.py`, `library_reports.py`, `library_appearance.py`와 `library_frontend/src/`가 진입점이다.

관련 회귀는 `public_tests/test_library_server.py`, `test_library_explorer.py`, `test_library_management.py`, `test_library_organize.py`, `test_library_work_management.py`, `test_library_reports.py`, `test_review_followup_1_3_6.py`, `test_review_followup_1_3_7.py`, `library_frontend/folderlingProgress.test.mjs`다.

## AI 검토 경로

검토함은 기본 `사람 검토`와 `AI 검토`·`보존`·`전체` 보기로 나눈다. AI 의견은 사람 결정과 구분해 review evidence에 저장한다. AI 평가가 없거나 현재 파일 증거와 맞지 않는 열린 관계는 `AI 검토`(경로 `unclassified`)에 두고, AI가 사람에게 넘긴 관계(`human`)만 `사람 검토`에 둔다. 대시보드의 `AI 검토 대기`·`검토 사람 확인`은 같은 기준으로 세고 각각 `AI 검토`·`사람 검토` 보기로 연결한다(열린 검토 관계 수, queue 포함). 파일 탐색의 검토 필터는 queue 밖 활성 파일의 열린 관계를 사람 검토 경로로 표시한다. schema 20에서는 격리 정리 파이프라인이 사람 확인(`human_review`·`blocked`)으로 남긴 항목 수도 대시보드 다음 작업에 따로 표시한다. 분류·증거 기록 절차는 [AI 직접 검토 운영](../operations/ai-review.md#ai-평가와-사람-검토-분리)을 따른다.

화면 상단은 `/health`를 확인해 서버 연결 실패나 DB 장애와 WAL 복구용 백업 상태를 표시한다. 복구 작업은 [SQLite WAL 복구](../operations/state-maintenance.md#실행-중-wal-연결-장애)를 따른다.
