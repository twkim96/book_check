# 제목·시리즈 처리

## 파일명 분석과 제목 보호

Python `backend/normalizer.py`와 Chrome `extension/normalizer.js`는 같은 `NORMALIZER_VERSION`과 단일 파일 분석 결과를 유지한다. 지원 확장자·문법의 기계적 기준은 소스이며 parity 검증은 [개발 안내](../development/setup.md)를 따른다.

- NFC 경로·제목 정규화를 사용하되 실제 작업의 raw NFD 경로도 provenance로 보존한다. 정규화 뒤 충돌은 fail-closed한다.
- P/D 마커는 legacy 표시이며 작품 identity나 사람 판정 입력이 아니다.
- `[[제목]]`은 등급·상태어처럼 보이는 실제 제목을 보호한다. `{{힌트}}`는 사람이 지정한 구조 정보를 운반한다. 둘 다 temp에서 분석 의도를 전달하고 house 이름에서는 괄호를 제거한다. 해석 규칙은 검증된 문법만 추가한다.
- `04.5권`처럼 명시적 소수 권은 정확한 좌표로 보존한다. 일반 제목의 `3.11`을 임의로 소수 권으로 바꾸지 않는다.
- 선두 `신규/신작/갱신/업데이트/업뎃/재업로드/수정본/교체/추가`는 닫힌 등급·완결 상태문맥 또는 괄호로 닫힌 상태어일 때만 제거한다. 제목 속 일반 단어는 보존한다.
- 확인된 운반 접두사와 `CSS/판` 같은 제목 가능 토큰을 구분한다. 후자는 명시 작가·별도 제목·권/회차 좌표가 모두 있어야 제거한다.
- `1부완/3부작/2권합완`은 메타로 해석할 수 있지만 `Lv2부터/1968부터/k200 장갑차` 같은 제목을 숫자·단위 조합만으로 자르지 않는다. 제목 숫자와 뒤 좌표가 우연히 이어져도 실제 뒤 좌표에서 자른다. 부·권 좌표도 같다: 단위 뒤에 다른 낱말이 붙으면(`부터`·`부대`·`권력`) 좌표가 아니고, 붙여 쓰는 메타는 닫힌 토큰(`부완`·`부완결`·`부외`·`부외전`, `권완`·`권완결`·`권합완`·`권합본`·`권외`·`권외전`·`권까지`)뿐이라 `1부완벽`·`3권합의`·`1부작용`은 좌표가 아니다. `부작`은 소수점 뒤 숫자(`2.5부작`)를 받지 않는다. `외전 N (작가)`는 본편 권이 아니라 번호 외전이며, 소수 권과 정수 권이 함께 있으면 좌표를 정하지 않고 모호 범위로 표시한다. 전각 물결·하이픈 권 범위(`1－5권`)도 범위다. 이 규칙은 normalizer 버전을 올리지 않았으므로 이미 저장된 분석은 파일 이름·크기가 바뀌어 다시 분석될 때 반영된다.
- `(총243화)` 같은 닫힌 `총 N화/회/장/편`은 `1~243`이며 `총 N권/부`나 제목 속 `총`에는 적용하지 않는다.
- 완전한 작가 괄호 뒤 2~9 복사본 접미사만 제한적으로 무시한다. 일반 `-2`와 회차 범위는 보존한다.
- 작품명 없는 `제 N권`은 부모 이름을 범용 추측하지 않는다. 사용자 확인을 거친 개별 override를 사용한다.

stale 분석에 명시 `title_override_json`이 있으면 저장된 core/readable/catalog 제목을 보존하고 작가·좌표는 현재 이름에서 다시 계산한다. 저장 작가 재사용과 제목 override 보존은 별도 조건이다.

## 제목 교정과 재입고

수동 제목 화면은 플랫폼 성공 정보가 없는 파일을 대상으로 한다. 확장자를 보존하고 같은 Python normalizer로 새 core를 미리 보여준다. 보호·대표·관리 관계는 기존 제한을 따른다. 읽기 전용 후보 감사와 실제 적용 진입점은 `run_title_cleanup_candidates.py`, `run_title_cleanup_apply.py`다.

후보 감사는 DB/index snapshot이 유지되는지 검사한다. 기존 플랫폼 `ok` source의 제목이 바뀌면 종료 코드 3으로 실패한다. 새 target 충돌은 자동 병합하지 않는다. `file-metadata-sync`도 target 충돌·다대일 rekey에서 전체 transaction을 중단해 기존 성공 metadata를 섞지 않는다.

실제 적용은 preview의 건수·plan SHA, 현재 원본 identity·목적지·보호를 재검증한 뒤 backup·actual manifest·journal 아래 house에서 temp로 되돌린다. 과거 file ID·fingerprint는 비활성 이력에 남기고 다음 Folderling은 새 intake ID로 전체 중복 판정을 수행한다. 이름 충돌은 `_dup_N`으로 도서명을 바꾸지 않고 `title_cleanup_collision_N/`에 분리해 둘 다 보존한다. [동일 house 경로 재입고](intake.md#같은-house-경로-재입고)도 따른다.

core가 바뀐 파일에 과거 작품 metadata를 무조건 상속하지 않는다. 플랫폼 DB 갱신에서 현재 제목 identity를 다시 확인한다. 분석 의미가 그대로인 이름·위치 정리는 [관리 화면](library-ui.md#파일폴더와-작품-관리)의 별도 operation이다.

공식 제목을 확인한 메타데이터 미확인 파일은 관리 API의 이름 정리에서 `confirmed_title`을 제공해 같은 폴더에서 바로 교정할 수 있다. 회차·완결·판본 정보는 유지한다. core가 바뀌면 미분류 단일 파일에 한해 기존 작품·별칭·검토와의 충돌을 확인한다. 제목에 섞인 작가 표기를 제거하는 경우 `confirmed_author`로 그 근거를 확인하며 이미 분석된 다른 작가 표기는 보존한다. preview는 확인한 제목·작가, 분석 변경점과 목적지를 계획 SHA에 포함한다. 실행은 기존 file ID·fingerprint와 본문을 유지하고 복구 가능한 이동 journal로 파일명과 인덱스를 갱신한다. 플랫폼 상품은 교정된 제목으로 다시 확인한 뒤 연결한다.

여러 교정은 관리 API의 `/api/management/files/title-correction/preview`와 `/apply`로 묶을 수 있다. 선택 파일·대상 제목이 중복되지 않는지 재검증하고 한 actual run과 backup, manifest, 인덱스 갱신을 사용한다.

미확인 작품을 검토할 때는 분리할 근거가 있는 작가·권·회차 표기와 플랫폼 판매 수식어를 뺀 작품명을 비교한다. 작품명 글자와 순서가 그대로이고 특수문자·공백의 제거 또는 위치 차이로 설명되면 같은 작품 후보로 본다. 작가 정보 누락이나 플랫폼의 더 최신 회차는 후보 제외 근거가 아니며 로컬 회차는 유지한다. 작가 표기가 확인된 상태에서 충돌하거나 동일 작품의 상품이 여러 판본이면 상품 연결을 보류한다.

`run_title_cleanup_candidates.py --json-out`은 미확인 하우스 작품의 기호·공백 재검색 후보를 `symbol_review_candidates`에 기록한다. `빌어÷먹을>회귀`에서는 `빌어먹을회귀`를 제안한다. `목마>빌어%먹을<회귀`에서는 기호 경계로 분리한 `빌어먹을회귀`도 제안하며, 제외한 `목마`를 확인 근거로 함께 남긴다. 실제 교정은 플랫폼 상세와 제외한 표기의 의미를 확인한 뒤 제목 교정 미리보기를 사용한다.

## 시리즈 자동 묶음

Folderling의 마지막 `all_auto_ready` 단계는 이번 입고뿐 아니라 현재 DB의 전체 자동 가능 묶음을 다시 평가한다. 시리즈의 기준은 파일 두 개가 아니라 서로 다른 시작 좌표 두 개 이상이다.

- `1부 1권`과 `2부 1권`은 복합 좌표다. 부를 버리지 않는다.
- 시작점이 다른 회차 분할본은 일부 범위가 겹쳐도 별개 구성 파일로 보존할 수 있다. 시작 0과 1은 둘 다 작품 시작으로 취급한다.
- 같은 시작의 합본·완결 판본과 같은 1권의 병행 포맷만으로 시리즈를 만들지 않는다. 중복 여부는 앞 단계 본문 감사가 담당한다.
- 별도 웹연재 합본이 있어도 실제 권별 cohort가 두 권 이상이면 그 cohort만 묶는다. 합본을 임의로 섞거나 삭제하지 않는다.
- 양쪽에 명시된 작가 충돌만 자동 묶음을 막는다. 작가 누락은 정상 입력이다.
- 새 연속 EPUB/PDF 배치는 안전한 좌표·작가 조건에서 입고 중 작품 폴더를 만들 수 있다. 마지막 자동 단계는 loose TXT/EPUB/PDF, 기존·신규·누락권 묶음도 평가한다.
- 외전이 포함된 자동 묶음에는 본편 좌표가 하나 이상 필요하다. 단일 본편+외전은 자동 묶음 대상이고, 외전끼리만 있는 묶음은 `side_story_requires_two_main_coordinates`(호환을 위해 이름 유지)로 사람 승인을 요구한다.
- 수동 승인 관계는 `human_decision`, 자동 연결은 `strong_match`로 구분한다. 자동 작업이 기존 사람 관계를 덮어쓰지 않는다.

## 숫자 권 문맥

독립 정수 1~99가 제목 뒤에 있고 같은 후보 core에 서로 다른 숫자 두 개, 기존 명시 권/부, 또는 승인 managed work 근거가 있으면 권 좌표로 승격한다. house와 temp, 형식과 입고 시점을 함께 본다. 이름은 보존하고 DB·index 분석만 보강한다.

단독 숫자만 있는 일반 제목·100 이상의 합본 회차·날짜 꼬리·범위·외전 숫자·판본 마커는 이 근거로 재해석하지 않는다. EPUB/PDF의 `작품명 N (명시 작가)` 단권은 제한된 기존 문법으로 권을 추론할 수 있다. 숫자 전용 EPUB의 상위 폴더 문맥은 [OPF 검증 조건](duplicate-policy.md#epub-읽기-증거와-약한-문맥)을 따른다.

보호 제목·모호한 범위·작가 충돌·다른 판본은 보수적으로 남긴다. 특별판·특장판·한정판·소책자가 명시되고 시리즈 문맥이 있으면 소수 좌표를 사용할 수 있으며 일반판과 내용 판정을 먼저 수행한다.

## 병행 포맷과 좌표 충돌

같은 작품·같은 권의 PDF와 EPUB가 각각 하나이며 작가·work·parent가 명확하면 alternate format으로 같은 work의 서로 다른 variant/representative에 입고한다. 동일 확장자, 여러 기존 좌표 충돌, 다른 형식, 모호한 관계는 warning이다. TXT/EPUB 등 다른 병행 포맷을 실제 시리즈 안에 보존하는 것과 신규 동일 좌표 입고 허용을 혼동하지 않는다.

사람이 이미 한 폴더·한 work에 승인한 중복 권 판본은 `이미 한 폴더`로 표시하되 중복 좌표·판본 근거를 유지한다. 폴더 묶기는 내용 중복 판정을 대체하지 않는다.

## 이동과 복구

분권 화면은 후보 구성·결과 트리·건수·plan SHA를 확인한다. 실제 변경은 `.volume_group_staging`에 원본을 복사·검증하고 backup·actual manifest·`volume_group_merge` journal 아래 적용한다. 같은 run의 committed ingest/queue 수용 destination도 원본 증거를 다시 증명한 뒤 staging할 수 있다. 복원·수용은 파일 분석 identity를 같은 operation에서 갱신해 뒤 시리즈 단계가 새 권을 놓치지 않는다.

abandoned staging은 terminal run·unfinished operation 0·manifest의 경로/개수/size/SHA·예상 밖 파일 없음과 no-follow identity를 모두 통과해야만 정리한다. 알 수 없는 항목은 보존하고 actual을 차단한다. 물리 `_최근` 링크는 [입고 계약](intake.md#디렉터리unpack최근-입고)에 따라 생성·재지정하지 않는다.

## 코드와 회귀

`backend/normalizer.py`, `title_review.py`, `title_cleanup_*`, `file_analysis_repository.py`, `bare_volume_context.py`, `volume_policy.py`, `volume_review.py`, `volume_group_mutations.py`가 진입점이다.

관련 회귀는 `public_tests/test_title_review.py`, `test_title_cleanup_candidates.py`, `test_title_cleanup_apply.py`, `test_bare_volume_context_1_4_11.py`, `test_folderling_volume_auto.py`, `test_volume_review.py`, `test_volume_group_apply.py`, `test_volume_false_series_restore.py`다.
