# 로컬 도서 관리 API

## 접근 경계와 응답

`backend/library_server.py`는 localhost/127.0.0.1/::1에만 바인딩한다. `/api/`와 `/health`는 loopback Host를 요구하며(userinfo `@`가 섞인 Host는 거부) Origin이 있으면 http/https·loopback·같은 host:port를 확인한다. Origin이 없는 변경 요청도 브라우저가 `Sec-Fetch-Site`로 다른 사이트라고 알리면 거부한다. 다른 Origin/Host는 403이다. 별도 원격 로그인·공유/권한 API를 제공한다고 가정하지 않는다.

일반 응답은 `ok`와 `data`, 실패는 `error.code/message`다. preview의 blockers·item_count·plan_sha256과 현재 identity가 실행 계약이다. apply는 `confirm_count`·`confirm_plan_sha256` 등 해당 route의 승인 값을 받으며 변경 job을 HTTP 202로 반환한다. 프런트의 `src/api.ts`, `types.ts`와 서버 route가 필드 원본이고 내부 schema 전체를 API로 노출하지 않는다.

## 주요 surface

| Method·경로 | 역할 |
| --- | --- |
| GET `/health` | DB 실제 연결·schema·migration/build 상태 |
| GET `/api/dashboard`, `/api/services`, `/api/services/<id>` | 현황·service readiness |
| POST `/api/services/<id>/start` | 서비스 job 시작; 실행/대기 변경이 있으면 exclusive 차단 |
| GET `/api/catalog`, `/api/review/queue` | 작품·검토 projection; 검토 `audience=human` 기본값, `ai_followup`·`preserve`·`all` 보기 및 `audience_counts`. 검토 큐는 `cursor`/`next_cursor` offset 페이지(최대 100건)이고 DB 항목에 `candidate_file_id`·`reference_file_id`를 싣는다 |
| GET `/api/explorer/files`, `/files/<id>`, `/compare`, `/folders`, `/quarantine` | explorer prefix 아래 조회·상세·비교. `/folders` 목록 행의 `core_titles`는 최대 3개이고 전체 수는 `core_title_count` |
| POST `/api/review/titles/{preview,plan,apply}` | 제목 재입고 계획·승인 |
| GET `/api/review/volumes`, `/api/review/volumes/<case_id>` | 분권 케이스 목록(케이스별 파일 배열 `items` 제외)·단건(파일 배열 포함) |
| POST `/api/review/volumes/{preview,apply}` | 시리즈 구성·이동 계획 |
| POST `/api/management/relationships/{preview,apply}` | 현재 fingerprint의 사람 관계 |
| POST `/api/management/quarantine/...`, `/files/relocate/...`, `/folders/...`, `/works/...` | management prefix 아래 격리·복원·purge·폴더·work 계획/변경 |
| GET `/api/jobs`, `/api/jobs/<id>`, `/api/jobs/<id>/{log,events}` | persistent job·bounded 로그/event 조회. 목록(`/api/jobs`, 대시보드 `jobs`, 서비스 `active_job`·`latest_job`)은 `result`·`last_event`를 빼고 `has_result`만 싣는 요약이며, 전체 기록은 `/api/jobs/<id>`에서 읽는다. 화면 로그는 runtime 로그 폴더 안의 마지막 2 MiB와 `truncated`; 전체는 download |
| POST `/api/jobs/<id>/cancel` | queued 작업만 취소 |
| GET `/api/reports/dedup`, `/api/reports/dedup/<name>[/download]` | 구조화·legacy 보고서와 export |
| GET/PUT/DELETE `/api/settings/appearance` | 테마 조회·저장·초기화 |

중괄호는 해당 endpoint 집합의 설명이며 실제 URL에 넣지 않는다. 탐색기·management 축약 경로는 각 prefix에 이어 붙인다. 추가 route·다운로드·preset 필드는 서버 선언을 확인한다.

## Health와 job 의미

health는 version·build_commit·build_dirty·schema·migration_state를 반환하며 파일 존재 확인 외 실제 read-only DB 연결을 수행한다. missing/unavailable/maintenance는 503이고 migration gate는 maintenance다. health ok는 전체 파일 Doctor·실제 변경·UI/Chrome 인수 통과를 뜻하지 않는다.

job의 queued/running/succeeded/failed/interrupted/cancelled/needs_review를 구분한다. 대기 등록은 영구 실행 권한이 아니며 current plan이 바뀌면 `reconfirmation_required`로 needs_review가 된다. 재시작된 queued/running job은 자동 강행하지 않는다. Folderling actual 연결은 명시 run 증거를 사용한다. [웹 관리 사양](../SPEC/library-ui.md#job-대기와-전체-진행도) 참고.

runtime은 Git 제외 local 저장이며 비밀·도서 본문이 포함될 수 있는 raw log를 외부에 보내지 않는다. API 회귀는 `public_tests/test_library_server.py`와 각 provider의 공개 테스트를 사용한다.

프런트 빌드의 `/assets/` 파일은 내용 해시 이름이라 `Cache-Control: public, max-age=31536000, immutable`로 내려가고, `index.html`과 SPA 경로는 매번 재검증한다.
