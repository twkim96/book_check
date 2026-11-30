# Chrome 다운로드 확인 확장

## 설치와 인덱스

canonical 소스는 Git에서 추적되는 `extension/`이다. MV3 module service worker와 `normalizer.js`를 사용한다. `extension/file_index.json`과 `_metadata/` 등 생성물은 Git 제외다. manifest의 현재 확장 버전은 2.14이며 서버 버전과 별개다.

1. Chrome 확장 관리 화면에서 개발자 모드를 켜고 `extension/`을 압축 해제된 확장으로 로드한다.
2. Scanner가 만든 `file_index.json`을 팝업에서 업로드하거나 배포된 bundled index를 사용한다. legacy 이름 배열 `file_list.json`도 호환한다.
3. 소스 변경 뒤 확장과 대상 탭을 새로고침한다. 브라우저가 실행 중인 이전 content script는 새 소스를 자동 반영하지 않는다.

로컬 파일과 Chrome 다운로드 기록을 검색한다. 업로드는 v2 core/author/max/effective_max/unit/complete와 모호 범위·시작/끝 회차를 보존하고 runtime 오류를 표시한다. 수동 업로드 index는 `source: manual`과 업로드 시각을 meta에 남기며, 그보다 오래 생성된 bundled index가 덮어쓰지 않는다. bundled index 실패 시 저장된 로컬 index를 유지하고, 검색 데이터 로딩이 실패해도 다음 검색에서 다시 시도한다. JS normalizer의 percent 해독은 Python `unquote`처럼 잘못된 바이트만 U+FFFD로 바꾼다. JS normalizer는 Python과 같은 외전 낱말 규칙(`에필로그 포함`은 외전이 아님, 홀로 쓴 `외`·`外`만 외전)과 확장자 제거 직후 한 번의 percent 해독을 쓰며, parity 검사는 core·readable과 함께 `analyzeTitle`의 범위·단위·권 좌표·모호·완결·외전 필드를 비교한다. 팝업 업로드는 없는 `span_ambiguous`를 없는 값으로 두어 구버전 v2 index의 `max_number` 호환을 유지한다. 검색 실패는 팝업에 오류로 표시하고 "중복 없음"으로 보이지 않는다. 검색 캐시 key는 구분자·단위를 보존한 질의다(`1-5권` ≠ `15권`). 보유 판정은 질의와 같은 단위의 강한 일치를 먼저 비교한다. Python/JS normalizer parity는 [개발 검증](../development/setup.md#검증)을 따른다.

## 지원 사이트와 선택 검색

EnterJoy, Tcafe21, Pastebin, Chating Wiki, Lamu와 해당 manifest 주입 범위에서 제목 옆 로컬 검색·웹 정보 아이콘을 붙인다. Lamu는 확인된 상세 제목 selector, Pastebin은 개별 줄, Chating Wiki는 자료함 카드·게시판 행과 동적 추가 항목을 처리한다. Chating 제목의 표시 `+` 공백 변환은 사이트 adapter에만 적용해 공용 `C++/1+1` 제목을 보존한다.

Lamu의 제목 및 선택 검색은 제목 끝의 `[개별 회차 및 병합 파일, 파일형식: TXT, HTML, EPUB]` 형식 안내를 공용 제목 분석 전에 제거한다. 파일형식이 달라지거나 목록에서 안내가 `…` 또는 `...`로 잘려도, `[개별 회차 및 병합 파일` 표식과 이어지는 파일형식 안내로 식별되면 제거한다. 앞에 있는 `[완결]`과 회차는 검색 입력에 남긴다.

일반 우클릭 메뉴는 유지한다. 선택 제목의 Command+우클릭, 브라우저 확장 context menu, Command+Shift+L은 같은 선택 검색 모달을 사용하고 웹 정보를 함께 요청한다. 사이트 모달 위에서도 보이도록 dialog top layer를 쓰며 아이콘 hover tooltip은 비차단 popover를 사용한다.

선택 텍스트가 없으면 context menu/Command+우클릭은 확인한 제목·줄을 사용할 수 있다. Command+Shift+L은 브라우저가 포커스인 선택 텍스트 명령이며 지원 사이트 밖이나 선택 없음에서는 조용히 종료한다. 검색어가 없는 일반 우클릭은 가로채지 않는다. 다른 확장과 단축키가 충돌하면 `chrome://extensions/shortcuts`에서 사용자가 바꾼다.

로컬 검색은 정확 이름·core·포함·fuzzy 후보를 구분한다. fuzzy는 확정 중복이 아니다. 보유 coverage 색은 양쪽 편수/단위가 명확하고 비교 가능한 경우에만 covered이며, 미상·단위 불일치·느슨한 결과는 이유를 표시한다. 수치나 돋보기 색만으로 파일 처분을 결정하지 않는다.

## 웹 정보의 점진적 표시

`content.js`의 `requestWebStats`는 세 platform에 독립 `lookupWebStatPlatform` message를 보내고 각각 끝날 때 모달을 갱신한다. 한 platform timeout/message 실패가 다른 결과를 막지 않는다. 로컬 중복 조회와 웹 metadata 요청은 별도 경로다.

content와 background는 query/platform별 promise·결과를 cache한다. 성공은 6시간, 실패는 1분 TTL이며 fetch timeout은 background의 platform별 상수가 기준이다. 늦은 응답은 현재 열린 query/modal과 맞을 때만 표시한다.

Kakao BFF search는 웹소설 `category_uid=11`, 상세는 overview를 사용한다. declarative rules는 Kakao Referer만 설정하며 extension의 실제 Origin을 덮어쓰지 않는다. 원격 endpoint·응답 확인은 [플랫폼 연동](../integrations/platforms.md)에 있다. Chrome의 즉시 웹 조회는 SQLite 카탈로그 DB 갱신과 구분한다.

## 검증과 한계

`extension/check_context_search.mjs`는 사이트 주입·선택 진입점·native menu·platform 부분 응답·Kakao 요청 규칙을 합성 환경에서 검증한다. `check_normalizer_parity.py`는 제목 분석 동치를 확인한다.

2.14의 설치된 Chrome 재로드, 실제 platform 부분 응답, top-layer 모달/tooltip, 메뉴·단축키 UX는 별도 실제 인수 항목이다. 코드 검증만으로 통과를 선언하지 않는다. [TODO](../TODO.md#실제-환경-인수)에 완료 조건이 있다.

주요 소스는 `extension/manifest.json`, `background.js`, `content.js`, `popup.js`, `normalizer.js`, `rules.json`, `style.css`다.
