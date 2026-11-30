# 플랫폼 카탈로그

## 제목 원본과 수집 대상

플랫폼 수집은 파일 입고와 별개다. DB `file_analysis`의 readable/query/core·작가·범위를 사용하며 파일명을 매번 다시 파싱하지 않는다. 일반 수집은 아직 platform row가 없는 작품을 이어서 조회한다. 첫 `not_found/error`를 시간이 지났다는 이유만으로 매번 sweep하지 않는다. 파일 이동·삭제나 file index 갱신은 수행하지 않는다.

사용자 서비스는 `플랫폼 DB 업데이트`로 신규/미수집 플랫폼의 status·인기·원격 identity·표지·장르·태그를 한 job에서 수집한다. `platform-metadata`/`platform-identity`는 호환 CLI/direct endpoint를 유지한 숨김 유지보수 작업이다. 인증·endpoint·CLI는 [연동 안내](../integrations/platforms.md)에 있다.

## Remote identity와 쓰기 경계

검색에는 회차·완결·작가를 제거한 전체 readable 제목과 부제목을 사용한다. 사이트 presentation suffix·공백·표시 구두점만 제한 정규화하고 `+`, `&`, `#`, apostrophe 같은 identity 기호를 보존한다. 전체 제목 equality를 공격적인 core 추출만으로 거부하지 않는다. exact title 후보가 여러 개거나 제공된 author evidence가 충돌하면 자동 선택하지 않는다. URL 경로에 넣는 원격 ID는 영숫자·`_`·`-`만 허용하고, 저장하는 `remote_url`은 https만 받는다(화면 링크도 https만 연다). 플랫폼 HTTP는 같은 사이트의 https로만 redirect를 따르고 응답 크기를 8 MiB로 제한하며 전송 중단은 일시 오류로 다룬다. 빈 태그 응답은 저장된 장르를 지우지 않는다. 공개 페이지에 placeholder 표지만 있는 노벨피아 작품은 메타데이터 보완 때 로그인 조회로 표지를 다시 찾는다. 기존 인기 상향갱신 중 로그인 묶음이 실패해도 이미 읽은 시리즈·카카오 값은 저장한다.

현재 `ok`에는 `remote_id`와 `remote_title` 증거가 필요하다. Series/Kakao 저장 ID는 상세 direct 조회만 사용한다. timeout/403/5xx/parser 실패·판매중지는 다른 ID라는 증거가 아니므로 search fallback이나 ID 자동 교체를 하지 않는다. 실제 제목 mismatch는 `identity_conflict`, 판매중지 상세는 `direct_unavailable`이다. 기존 성공 identity·인기·metadata를 보존한다. 다른 platform writer 결과도 current remote ID와 맞아야 쓴다.

대상은 query title·title revision과 expected row status/ID/last_attempt snapshot에 묶이며 write transaction에서 CAS한다. expected absence가 사라지거나 제목/row가 바뀌면 `stale_target`으로 쓰지 않는다. 잘못된 성공 ID 무효화는 검증 backup과 expected ID/title을 명시한 유지보수 명령으로만 수행하며 새 ID를 자동 설치하지 않는다. tombstone은 일반 수집/실패 재검사가 오매칭을 재설치하지 않게 보호한다.

## Metadata와 기존 성공값 보존

장르는 platform별 단일 값이고 태그는 `catalog_platform_tags`에 순서를 유지해 저장한다. `tags_collected_at`은 파싱한 태그 목록을 받은 시각이다. 목록을 한 번도 받지 않았으면 NULL이다. 표지는 platform별 nullable HTTPS 직접 이미지 URL이며 이미지 bytes를 DB에 저장하지 않는다. 소스 parser는 [연동 페이지](../integrations/platforms.md#응답과-선택-metadata)를 따른다.

optional metadata나 refresh 실패는 성공 status·ID·metric·cover·genre/tag·과거 success timestamp를 지우지 않는다. 현재 구현은 실패 attempt/error를 기록하고 다음 성공에서 오류를 해소한다. `refresh-metadata`는 성공 row의 누락 snapshot/cover를 저장 ID로 채우며 popularity를 바꾸지 않는다.

플랫폼 DB 업데이트·실패 재검사·기존 인기 상향갱신은 응답에 있는 작가 표시명을 같은 작품·플랫폼의 `catalog_platform_authors`에 저장한다. 시리즈는 상세의 글 항목, 카카오페이지는 overview의 authors, 노벨피아는 검색 결과의 writer_nick을 사용한다. 인기값이 늘지 않아도 작가명은 저장하며, 같은 상품에서 작가명이 비어 있거나 조회가 실패하면 기존 이름을 보존한다. 작가명은 화면의 플랫폼별 수집 근거에 표시한다. 파일명에서 추출한 작가 정보와 플랫폼의 작가 표기는 각각 유지한다. 표시는 플랫폼 원문을 따르며 동명이인 판정은 하지 않는다.

같은 세 작업은 소개글을 작품·플랫폼별 `catalog_platform_synopses`에 저장한다. 기존 조회 응답에서 소개글만 추출해 줄바꿈이 있는 일반 텍스트로 보관하며, 인기값 증가와 관계없이 같은 상품의 새 소개글을 반영한다. 응답 누락·조회 실패는 기존 값을 보존한다. 화면의 플랫폼별 수집 근거에서 확인할 수 있다. [응답에서 소개글을 읽는 위치](../integrations/platforms.md#응답과-선택-metadata)를 참고한다.

카카오페이지와 노벨피아의 같은 상품에서 태그를 받으면 기존 순서 뒤에 새 태그를 추가한다. 기존 태그가 빠진 응답은 빈 목록이라도 기존 값을 보존한다. 응답의 태그 목록, 빠진 태그, 작품·상품 ID, 확인 시각은 DB 옆의 `<DB 파일명>.tag-removal-candidates.jsonl`에 추가한다. 기록은 수집 당시의 관찰이므로 후처리에서 현재 상품 ID와 전체 원본 목록을 대조해야 한다. 반복 관찰이 기록될 수 있으며 자동 삭제는 하지 않는다. 시리즈 앱 태그는 웹 갱신 대상에서 제외된다.

신규 수집 뒤 보완은 그 job에서 실제 조회한 title/platform pair만 대상이다. network write 전에 `settings` durable completion queue를 남기고 primary 결과와 queue state를 같은 transaction에서 갱신한다. 다음 update는 중단 queue부터 reconcile/resume한다. 미완료·판단 필요 pair는 service readiness와 `needs_review`에 반영한다. 활성 house 파일의 제목에서 사라진 pair는 `retired`(`title_not_in_library`)로 닫아 완료로 센다. 이 재개 기능과 metadata 전용 backoff/attempt 정책의 미완료 설계를 구분한다. [TODO](../TODO.md#보류된-설계와-계측) 참고.

## 실패 재검사와 인기값 갱신

`retry-failed`는 현재 platform 쌍을 선택한다. Series/Kakao 중 하나가 성공이면 그 둘의 실패 부분만, NovelPia만 성공한 작품은 제외한다. 세 플랫폼이 모두 not_found/error이면 세 플랫폼을 확인한다. cutoff를 저장해 중단 재실행은 같은 cycle을 이어가고 완주 뒤 다음 요청은 새 cycle이다.

`refresh-existing`은 대표 인기값이 있는 현재 `ok`를 대상으로 한다. Series 다운로드, Kakao 조회, NovelPia 조회/추천이 증가하면 count는 max로 저장한다. 채택 시 새 평점이 있으면 반영한다. 같은 상품에서 받은 태그는 인기값 변화와 별도로 위 정책을 적용한다. read/compare/write는 writer transaction에 묶여 경쟁 갱신도 큰 값으로 수렴한다.

인증 NovelPia 보완도 공개 검색처럼 로컬 작가를 전달해 다른 작가의 동명 작품을 거부한다. 인증 NovelPia 보완은 [계정·성인모드 검증](../integrations/platforms.md#인증-novelpia)을 따른다. 한 platform의 실패가 다른 성공 결과 저장을 막지 않는다. API catalog와 Sheet projection은 하나의 read transaction에서 files·stats·tags를 읽는다. 현재 top 목록에는 `ok` metric만 표시한다.

## 일반도서 메타데이터

대시보드의 **일반도서 메타데이터 채우기**는 별도 서비스다. 현재 하우스 파일 중 회차물 좌표를 제외한 EPUB·TXT·PDF에서 제목과 권차를 후보 근거로 사용한다. 파일별 결과를 같은 SQLite의 선택 테이블 `general_book_metadata`에 저장한다. 기존 스키마 번호의 DB에서도 첫 수집 때 이 테이블을 만든다. 성공한 웹소설 상품과 실패 이력은 두 작업에서 독립적으로 유지한다.

일반도서 이력이 없거나 제목·작가·파일 내용 등의 수집 근거가 바뀌면 조회한다. 완료·미발견·판본 검토 대기는 반복 실행에서 건너뛴다. 일시 오류는 다음 시도 시각을 기록한다. 서비스 상세에서 미발견·검토 대기·오류 항목을 수동 재검사에 넣을 수 있다. 처리한 파일은 건별 transaction으로 기록해 중단 뒤 이어서 실행할 수 있다.

일반도서 수집·판본 확인·표지 제공은 파일 식별자·크기·수정 시각으로 읽기 대상을 검증한다. 파일의 메타데이터 변경 시각인 `ctime`은 이 읽기 검사의 차단 조건에 포함하지 않는다.

EPUB에서 저자·번역자·출판사·ISBN·표지 등 확인 가능한 정보를 먼저 읽는다. 알라딘과 YES24는 공개 상품 검색과 구조화 상세 정보를 사용한다. ISBN은 978/979 ISBN-13과 ISBN-10의 체크섬을 확인하고 ISBN-10은 ISBN-13으로 바꿔 비교한다. 서점 상품 자동 연결은 유효한 로컬 ISBN과 전자책 판형이 일치하고 제목·저자 근거가 맞을 때만 한다. ISBN으로 판본을 확정할 수 없는 후보는 서비스 상세의 **일반 도서 정보 검토**에서 제목·저자·출처·표지를 비교하고 직접 선택한다. 현재 파일과 수집 결과가 바뀌면 다시 목록을 확인한다. EPUB 자체 표지가 있으면 우선하며, 표지 파일은 요청 시 해당 EPUB에서 읽는다. 수집 결과는 카탈로그 작품 상세의 파일별 일반도서 정보에 표시한다.

`FILE_CHECK_DATA4LIBRARY_API_KEY`가 설정된 경우 로컬 ISBN으로 [도서관 정보나루](https://www.data4library.kr/apiUtilization)의 한국십진분류를 보완한다. 서점 분류와 정보나루 분류는 출처별 값을 보존한다.

## 코드와 회귀

`backend/platform_catalog.py`의 `record_platform_metadata_results`, `record_platform_results`, `resume_metadata_completion_cycles`, stored-ID lookup과 `backend/run_platform_catalog.py`가 진입점이다. 제목 rekey는 `file_analysis_repository.py`를 사용한다.

회귀는 `public_tests/test_platform_catalog.py`, `test_platform_tags_1_4_18.py`, `test_platform_cover_url_1_4_24.py`, `test_platform_sheet_export.py`, `test_library_server.py`에 있다. fixture 성공과 실제 원격 parser/계정/Sheet 결과를 따로 확인한다.

일반도서 실행·이력은 `backend/general_book_metadata.py`, EPUB 및 서점 파싱은 `backend/general_book_sources.py`가 담당한다. `public_tests/test_general_book_metadata.py`에서 독립 수집, 재실행, 판본 검토와 API를 검증한다.
