# Google Sheet 카탈로그

## 단방향 projection

Sheet는 SQLite 조회용 export다. Sheet 편집값을 DB로 가져오지 않으며 exporter는 SQLite read-only/query-only 연결의 같은 transaction에서 보유 files·stats·tags를 읽는다. 활성 house 작품 한 개당 한 행을 만들고 platform 미조회/not_found/error라도 도서 행은 유지한다.

`도서 목록`의 고정 열은 원본 도서명·작가·장르·보유 범위·조회 수(A:E)와 상단 두 행이다. 조회 수는 현재 ok인 Series 다운로드·Kakao 조회·NovelPia 조회의 수집값 합이며 값이 하나도 없으면 빈칸이다. 뒤에는 platform별 제목·metric·평점·장르/태그·열기 hyperlink를 보존한다. `수집 오류`는 실제 error만 보여준다. 표지 metadata 수집을 이미지 바이너리 export로 확대하지 않는다.

## 인증 설정

빈 Spreadsheet를 만들고 서비스 계정 이메일에 편집 권한을 공유한다. 인증 JSON·Spreadsheet ID는 Git에 넣지 않는다.

환경 설정은 `FILE_CHECK_GOOGLE_CREDENTIALS`와 `FILE_CHECK_GOOGLE_SPREADSHEET_ID`다. 둘 다 있으면 우선하며 하나만 있으면 private 설정과 섞지 않고 오류로 처리한다.

환경 전달이 없는 설치는 `~/.config/book_check/google-sheet.json`의 현재 사용자 소유 regular file, 권한 `0600` 설정을 사용할 수 있다. `FILE_CHECK_GOOGLE_CONFIG`로 경로를 바꿀 수 있다. 안전 예시는 다음이며 실제 파일과 ID로 바꾼다.

```json
{
  "credentials_path": "/local-only/path/service-account.json",
  "spreadsheet_id": "spreadsheet-id"
}
```

readiness와 writer는 같은 `resolve_google_sheet_settings`를 사용한다. 최종 symlink·다른 owner·공개 권한·읽기 중 교체·과대 파일을 거부한다. 앱 private 설정을 컨트롤서버의 공용 LaunchAgent/PM2 manifest에 복사하지 않는다.

## 실행과 실패 처리

```bash
.venv/bin/python run_platform_catalog.py sheet-sync --dry-run
# 확인한 Spreadsheet에 export하도록 승인된 경우
.venv/bin/python run_platform_catalog.py sheet-sync
```

platform 수집 이후 연속 동기화는 승인된 `refresh ... --sync-sheet`로 연결한다. 임시 탭에 전체 값을 먼저 쓰고 성공했을 때만 `도서 목록`·`수집 오류`를 교체한다. 구 `작품 현황` 탭은 성공한 첫 전환에서 정리한다. 중간 실패를 완전 동기화로 보고하지 않는다.

batch 크기·values 요청 range 한도·timeout·bounded retry는 `backend/platform_sheet_export.py` 상수가 기준이다. rate-limit retry와 재개 시 staging/기존 탭 보존은 관련 공개 회귀로 확인한다. 실제 Sheet 쓰기 성공은 dry-run·인증 읽기·코드 테스트와 따로 검증한다.

코드는 `backend/platform_sheet_export.py`, CLI는 `backend/run_platform_catalog.py`, 회귀는 `public_tests/test_platform_sheet_export.py`다.
