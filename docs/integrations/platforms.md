# 플랫폼 서비스 연동

제품의 수집 대상·identity·실패 보존 계약은 [플랫폼 사양](../SPEC/platform-catalog.md)이 원본이다. 여기서는 구현이 소비하는 외부 응답·인증·실행 방법을 관리한다. endpoint는 코드에서 확인한 사용 경로이며 제공자가 영구 보장한 공개 API라고 가정하지 않는다.

## 요청 범위와 CLI

기본 batch는 25개 제목, title 안의 세 platform은 최대 3개 worker, 동일 platform 동시 요청은 하지 않는다. title 사이 기본 지연은 1초다. timeout·retry 기본값과 selector는 `backend/platform_catalog.py`가 기준이다. 다중 platform partial 성공은 보존하고 장시간 job은 첫 건·10작품 단위·마지막 진행 event를 기록한다.

```bash
.venv/bin/python run_platform_catalog.py refresh --dry-run
.venv/bin/python run_platform_catalog.py status
.venv/bin/python run_platform_catalog.py top --order-by series-download --limit 20
.venv/bin/python run_platform_catalog.py retry-failed --dry-run
.venv/bin/python run_platform_catalog.py retry-novelpia-auth --dry-run
```

대상을 확인한 수집은 `refresh`의 기본 제한 또는 승인된 `--all`을 사용한다. 기존 인기 상향은 `refresh-existing`, 과거 누락 optional metadata는 숨김 유지보수 `refresh-metadata`다. `file-metadata-sync`는 파일 분석 projection/rekey용이며 무조건 schema upgrade 명령으로 사용하지 않는다. 구 DB 변환은 [상태 유지보수](../operations/state-maintenance.md#schema-변환과-rollback)를 따른다.

## 응답과 선택 metadata

| 서비스 | 코드의 소비 경로·근거 |
| --- | --- |
| Naver Series | 소설 검색/작품 상세 HTML; 저장 product ID의 detail과 전체 작품 제목·다운로드·평점 |
| KakaoPage | `bff-page.kakao.com/api/gateway/api/v2/search/series`, `api/v1/content/overview?series_id=...`, `api/v1/content/about?series_id=...` |
| NovelPia | 공개 검색 JSON·상세 HTML, 필요 시 검증된 인증 검색 |

Kakao search는 웹소설 category 11로 제한한다. 장르는 Series 상세 `ul.end_info` 안 genre 링크, Kakao overview의 `result.content.sub_category`, NovelPia 검색 `novel_genre_arr` 첫 값이다. tags는 Kakao about의 `result.theme_keyword_list[*].title`, NovelPia genre 배열 전체를 원 순서로 보존하며 필요한 경우만 상세 `p.writer-tag > span.tag` fallback을 사용한다.

소개글은 Series 상세의 `._synopsis` 전체본에서 접기·더보기 컨트롤을 빼고 읽는다. Kakao는 overview의 `result.content.description`, NovelPia는 상세 URL과 제목이 일치하는 페이지의 `.synopsis-story`를 사용한다.

Series 표지는 상세 `og:image`에서 읽는다. NovelPia는 상세 `og:image`와 검색의 표지 필드에서 공용 이미지와 성인 표지 안내 이미지를 제외한다. 검색 결과의 개별 표지는 상세 응답에 개별 표지가 없을 때 사용한다. 인증 상태에서 저장 ID로 상세를 조회할 때는 페이지의 작품 URL과 제목이 일치하면 본문에 표시된 표지도 사용한다. 후속 응답에서 표지가 가려져도 같은 ID의 기존 개별 표지를 보존한다. Kakao overview thumbnail은 CDN 원본 o1 직접 URL로 만든다. 호스트 주소만 있는 값은 표지 URL에서 제외한다. 새로 저장할 확실한 HTTPS 표지가 없으면 NULL이다. 표지는 플랫폼별로 관리한다.

응답 구조 변화·parser 오류를 작품 없음으로 오해해 `not_found`에 저장하지 않는다. 저장 ID에 대한 timeout/403/5xx와 판매중지 처리, 다른 remote object 자동 전환 금지는 플랫폼 사양을 따른다. 실제 외부 parser·Chrome CORS는 합성 fixture와 별도로 확인한다.

## 시리즈 앱 작품 태그 수집

시리즈 웹 상세에서는 장르를 읽는다. 앱 작품 정보의 일반 태그와 인사이트 키워드는 로그인된 Android 기기에서 `tools/series_insight_adb.py`로 수집할 수 있다. 공식 앱을 설치하고 로그인한 기기의 ADB serial을 지정한다.

```bash
adb devices
PYTHONPATH=backend .venv/bin/python tools/series_insight_adb.py \
  --serial DEVICE_SERIAL --limit 20 \
  --output .dedup_state/audits/series-insight/keywords.jsonl
```

스크립트는 DB에서 성공한 시리즈 상품을 읽고, 모바일 상세 HTML의 상품 ID와 작품명을 확인한 다음 앱용 작품 ID를 추출한다. 공식 앱 링크로 작품을 열고 정보 탭에서 소개문 위의 클릭 가능한 태그와 인사이트 하이라이트의 키워드를 각각 읽는다. 결과 JSONL에는 웹 상품 ID, 앱 작품 ID, 상태, 일반 태그, 인사이트 키워드와 중복을 제거한 합집합을 기록한다. 실행에는 AI 호출이 필요 없으며 플랫폼 DB를 읽기 전용으로 사용한다.

진행 로그에는 작품명과 웹 상품 ID, 수집 상태, 위치별 태그 수가 나온다. 실패하면 확인에 실패한 단계 또는 예외 종류와 HTTP 응답 코드를 확인할 수 있다. 도서 목록이 들어간 로그와 결과 파일은 비공개 경로에 저장한다.

같은 출력 경로로 실행하면 현재 버전으로 완료한 행을 건너뛴다. 인사이트만 검사한 이전 결과는 일반 태그도 읽도록 다시 검사하고, 새 결과를 같은 파일에 추가한다. 같은 작품에는 마지막 행을 사용한다. `--retry-unresolved`를 추가하면 링크·화면 확인에 실패한 현재 버전의 행도 다시 시도한다. 작품 정보를 작가·출판사 등의 항목이 나올 때까지 확인하고 두 위치 모두에 태그가 없으면 `no_tags`를 기록한다. 특정 웹 상품 번호는 `--product-no`를 반복해 선택한다. `--all`은 전체 성공 행을 대상으로 한다. 수집 중에는 같은 기기의 화면을 스크립트가 조작한다.

ADB 오류나 앱 화면 전환이 실패하면 같은 기기가 돌아오기를 최대 120초 기다리고, 작품을 다시 열어 총 3회까지 시도한다. 연결이 돌아오지 않거나 재시도가 모두 실패하면 현재 작품까지 기록하고 멈춘다. 로그인 화면이 나오면 중단한다. 중단 원인이 된 작품은 이후 같은 출력 경로로 실행할 때 기본 재검사 대상이다.

## 인증 NovelPia

계정 설정은 `FILE_CHECK_NOVELPIA_EMAIL`, `FILE_CHECK_NOVELPIA_PASSWORD`다. 인증값을 Git·DB·명령 인자·로그에 쓰지 않고 실행 셸 또는 서비스 관리자의 private 환경 설정으로 제공한다. 기존 관리자의 환경 전달 방식을 확인하며 다른 앱의 설정을 임의 변경하지 않는다.

일반 수집/실패 재검사는 공개 세 platform이 모두 not_found인 제목에 한 번 인증 NovelPia 보완을 할 수 있다. `refresh-existing`의 기존 NovelPia 성공 row 공개 not_found도 인증 경로로 재확인할 수 있다. 필수 인증 작업은 `--require-novelpia-auth`를 사용한다. CAPTCHA·성인 본인인증 미완료·세션 검증 실패를 공개 not_found로 덮지 않는다.

인증 결과는 20작품씩 보류하고 작은 성인모드 응답으로 세션을 재검증한 뒤 저장한다. 만료 시 계정을 다시 읽어 재로그인하고 그 chunk만 재검색한다. 재검증까지 실패하면 해당 chunk를 쓰지 않고 중단한다. cutoff 기반 `retry-novelpia-auth`는 같은 cycle 재실행에서 이미 시도한 행을 건너뛴다. 다른 platform 성공값은 인증 chunk 실패와 별도로 보존한다.

## 관련 코드

`backend/platform_catalog.py`, `backend/run_platform_catalog.py`가 backend 계약의 원본이다. Chrome 즉시 조회는 [확장 사양](../SPEC/chrome-extension.md)과 `extension/background.js`·`rules.json`을 사용하며 DB update를 대신하지 않는다.
