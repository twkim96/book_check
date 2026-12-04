# 상태·cache·인덱스

## 상태 원본과 schema

SQLite가 stable file ID, 작품/판본/대표, 사람 decision, review, fingerprint/pair, actual run과 operation 이력의 원본이다. 파일명 마커·과거 TXT 로그·Chrome index는 decision 원본이 아니다. schema DDL은 `backend/state_schema.py`, 연결·validation·transaction은 `backend/state_repository.py`가 소유한다.

현재 서버/UI 세대는 1.6.0(`policy_manifest.RELEASE_VERSION`), auditor 정책 세대는 1.5.5, normalizer는 1.3.4, schema는 20이다(운영 DB는 2026-12-01 변환). 판정에 영향을 주는 버전 묶음은 `backend/policy_manifest.py`가 정한다. 현재 쌍 정책은 `1.5.5-copy-selection-v3`, 사본 선택은 `copy-selection-v3`, 2단계 정리는 `quarantine-cleanup-1.1`이다. 사본 판정 변경은 기존 쌍 캐시 사용을 중단한다. `content-map-2`는 별도의 고정 회차 패턴을 쓰므로 기존 지도와 탐지 watermark를 재사용한다.

`validate_schema`는 필요한 열·인덱스·trigger를 손으로 적은 목록이 아니라 `SCHEMA_SQL`로 만든 기준 schema에서 얻는다. 모든 표의 열, 모든 인덱스(고유 pair 인덱스 포함), trigger·인덱스 정의 본문이 이 빌드와 같아야 한다. 이름만 같고 본문이 이전 schema인 guard도 거부한다. schema 20에서는 `settings.quarantine_pipeline_cutoff`가 있어야 하고 형식이 맞아야 한다. 새로 만든 DB는 `{0, 0}`으로 시작한다. 변환 원본(schema 19) 검증은 schema 20 파이프라인 객체와 버전에 묶인 fingerprint guard 본문만 제외한다.

`transaction()`은 SIGINT·SIGTERM으로 중단돼도 rollback한다. 같은 프로세스에서 root lock 획득에 실패해도, 이미 lock을 쥔 쪽의 재진입 기록은 남는다. normalizer·fingerprint·pair·revalidation 정책은 독립 버전이며 각각 소스 상수가 기준이다. 제목 parser나 실행 방식만 바뀌면 본문 fingerprint를 무조건 다시 읽거나 새로 만들지 않는다. [변환·rollback](../operations/state-maintenance.md#schema-변환과-rollback)을 따른다.

## 불변 fingerprint payload

fingerprint는 identity와 본문 policy에 묶인 불변 증거다. 큰 front/tail anchor는 길이 framing한 canonical UTF-8 bytes의 SHA를 주소로 하는 공유 `anchor_payload_objects`의 `zlib-6-v1` BLOB에 저장하며 `fingerprint_anchor_refs`로 연결한다. 문자열 단순 결합은 사용하지 않는다.

schema 19부터 fingerprint에 기대 `anchor_payload_state=none|present`와 hash를 고정한다. missing/unexpected/wrong ref, legacy TEXT, checksum·framing·UTF-8·길이·bounded decompression 실패는 validator/Doctor/lazy load가 차단한다. object·ref·fingerprint는 update/delete 금지다. clone/recovery는 새 fingerprint ID와 같은 기대 payload 증거를 연결한다.

writer는 object 검증과 fingerprint/ref 기록을 같은 transaction에 묶는다. connection-local schema writer 함수와 trigger가 이미 열린 구형 writer의 INSERT도 거부한다. routine initializer·서버·Folderling·platform은 schema 17/18 payload 변환과 19→20 변환을 자동 수행하지 않는다.

schema 20은 격리 정리 파이프라인 테이블(`quarantine_evidence`·`quarantine_items`·`quarantine_item_events`·`ai_assessments`·`review_batches`·`recall_watermarks`)과 `operations`·`review_items` 조회 인덱스를 추가한다. 근거·이벤트·AI 판정은 trigger로 update/delete를 거부한다. `quarantine_items`의 생성과 상태 변경은 같은 operation의 최신 이벤트가 그 전이를 기록한 경우에만 허용되며, `purged`·`restored`는 종료 상태다. 근거 행은 원 operation의 discard·keep file과 fingerprint가 같아야 들어간다. 격리 operation의 `committed` 전이는 같은 transaction에서 근거·item을 만들고, purge·restore·purge 재검증 commit은 부모 item 상태를 옮긴다. 세부 관계는 [격리 정리 파이프라인](../design/quarantine-review-pipeline.md)에 있다.

## Cache와 검증 재사용

- fingerprint 정책은 본문 분석 의미, pair 정책은 분류/evidence 의미, auditor 버전은 배포 계약이다. pair 정책만 바뀌면 fingerprint를 유지한다.
- warm hit는 pair의 created_at/evidence나 현재 open review를 반복 쓰지 않는다. 누락·약한 과거 evidence·방향 변경만 현재 filesystem identity/fingerprint 확인 후 보정한다.
- concurrent fingerprint/pair miss는 canonical unique row에 수렴한다. fingerprint 증거가 다르면 조용히 섞지 않고 중단한다.
- preload는 hash·길이·상태·identity를 먼저 읽고 큰 anchor는 실제 TXT 정밀 비교 cache miss에만 지연 로드한다.
- 변하지 않은 house 분석은 warm auditor가 last_seen까지 다시 UPDATE하지 않는다. Scanner가 실제 관측 시각을 기록한다.
- ordered-body sequence는 마지막 비교 참조 직후 해제하며 peak/final cache·eviction·RSS를 보고한다.
- 원버튼의 opaque preflight receipt는 같은 process·run ID·DB·roots·root lock에서 한 번만 소비해 중복 readiness/snapshot 검사에 사용한다. mutation 직전 검증·final Doctor를 없애지 않는다.
- 웹 관리 작업(`library_management.py`·`library_organize.py`)도 같은 receipt를 쓴다. root lock 안에서 실행한 변경 전 full Doctor가 깨끗하고 그 뒤 token 발급 전까지 DB main/WAL/journal identity가 그대로일 때만 `issue_actual_run_token(..., reuse_preflight_doctor=True)`가 run에 묶인 receipt를 등록하고, `prepare_actual_run`이 이를 소비해 readiness Doctor를 반복하지 않는다. 사이에 fingerprint 준비 등 쓰기가 있으면 receipt 없이 readiness가 full Doctor를 실행한다.
- `doctor_issues`는 깨끗한 결과를 같은 범위(allowed run·파일 검사·integrity)와 검사 시작 전 storage identity로 process 안에 기록한다. `reuse_clean_result=True`는 그 identity가 그대로일 때만 다시 검사하지 않는다. 문제가 있던 결과, transaction 안의 검사, 특수 schema 모드는 재사용하지 않는다. 현재는 관리 변경 뒤 index 갱신 Doctor 다음의 사후 Doctor(`_after_mutation`)만 이를 쓴다.
- 파일명 parser 결과는 이름 기준으로 process 안에 한 번 캐시한다(`normalizer.analyze_name_shared`, parser는 이름만 읽는 순수 함수이고 값은 모두 불변). DB projection index·Folderling dedup index 로드·auditor house inventory·회차 관계 판정·파일 분석 행(`build_file_analysis`)·좌표 열·bare 분권 문맥·EPUB 검토 문맥이 같은 캐시를 쓰며, 호출마다 새 dict를 받는다. DB 분석 값·문맥 보정으로 덮는 필드는 사본에만 적용한다.
- 본문 정규화의 공백 제거는 `text_preview.strip_whitespace`(`str.split()` 결합)로 한다. Python `\s`와 같은 Unicode 공백 집합이어서 fingerprint·anchor·줄 sequence 결과는 정규식과 같다(전 code point 회귀). 정밀 비교의 위치 anchor 추출은 마지막 anchor 구간을 지나면 파일의 나머지를 읽지 않는다.
- snapshot inventory는 검증된 현재 identity와 parser 결과를 메모리로만 다음 auditor에 전달한다. schema·root·normalizer·revision 불일치면 fallback하고 종료 때 입력 전체 identity를 재확인한다. 다음 실행에 영속 신뢰 token으로 상속하지 않는다.
- full SQLite integrity는 preflight·첫 mutation·최종 projection 경계에서 수행한다. receipt는 DB main/WAL/journal identity와 run에 묶이며 Doctor 중·직후 또는 게시 중 commit도 새 검증으로 덮어쓰지 않는다. 파일 Doctor·schema·unfinished 검사와 fallback full integrity는 유지한다.

## Identity와 ctime 보정

파일 변경 판단은 dev/inode/size/mtime을 사용한다. `ctime`과 `atime`은 내용 변경 기준이 아니다. `ctime`만 달라져도 작업을 중단하거나 fingerprint·본문 cache·preview 계획을 무효화하지 않으며, ctime 보정용 SHA 재검사·receipt·journal 재작성도 수행하지 않는다. 기존 DB 열·manifest·완료 journal·fingerprint에 기록된 ctime은 호환성과 과거 증거 보존을 위해 그대로 둔다.

- 크기·수정시간 변경은 재분석 대상으로 보고, dev/inode 변경은 파일 교체로 처리한다. 같은 크기의 내용 수정도 일반적인 편집에서는 mtime으로 감지한다. 크기와 mtime을 모두 의도적으로 보존한 내용 수정은 stat cache만으로 감지할 수 없다. 실제 입고·격리·복원·영구 삭제에서 원래 요구하는 SHA와 본문 증거 검증은 유지한다.
- copy/verify/consume·keep·대체 대표·강한 본문 동등성·복구는 기존 전체 SHA 검사와 dev/inode/size/mtime으로 소유권·내용을 확인한다. 읽는 도중 ctime만 변해도 추가 hash나 중단을 하지 않는다. symlink/hardlink·파일 교체·허용하지 않은 경로·실제 크기/mtime 변경은 계속 차단한다.
- active manifest·backup은 현재 소유권·단일-link·no-follow 경로·원 dev/inode/size/mtime을 확인한다. manifest의 `0600` 권한 검사는 유지하며, 명시 full-evidence 검증은 실제 SHA를 다시 계산한다. ctime만 바뀌었다는 이유로 별도 SHA 검증이나 기록 변경을 하지 않는다.
- Scanner·auditor·filename 분석·본문 cache는 ctime을 재분석/조회 key로 사용하지 않는다. 기존 fingerprint 버전에 ctime이 포함되어 있어도 현재 정책·파일·크기/mtime·dev/inode가 맞으면 재사용한다. 사람 판정·대표·기존 fingerprint 연결은 ctime 때문에 해제하지 않는다.
- 명시 quarantine restore의 과거 device drift 허용은 원 journal 경로·inode·size·mtime·SHA에 묶인다. 원 journal을 보존하며 새 목적지 분석/fingerprint는 정상 복원 경로에서 갱신한다.
- 격리본의 보관 증거(custody)는 원 격리 journal의 목적지 증거다. 두 경우만 예외로 인정하며, 영구 삭제와 복원 미리보기가 같은 규칙(`decision_store.quarantine_custody_matches`)을 쓴다. 불변 operation은 고치지 않는다. 1) 복사 뒤 rollback된 복원이 다시 만든 격리 사본: 그 복원 journal의 source 증거로 확인한다. 2) 비활성 격리본의 device-only drift: inode·size·mtime·SHA가 같고, `files` 행이 같은 경로의 비활성 격리본이며, 격리 폴더와 temp root가 지금 같은 장치일 때만 인정한다. 이때 실행 journal과 unlink는 새로 확인한 증거로 고정한다. 활성 keep의 drift는 원버튼 재결합이 먼저다.
- 합본 채택 증거 `merge_proofs/<후보 SHA>.json`(상태 DB 옆)은 한 번만 쓰는 불변 증거다. 같은 후보에 다른 내용을 쓰면 거부하고, 합본 원본의 영구 삭제가 이것으로 포함 판정을 다시 한다. 용량을 이유로 지우지 않는다.
- 원버튼의 APFS device-only mount 재결합은 별도 preflight다. mount 전체의 일관된 st_dev 변경만 backup 뒤 보정하며 inode/size/mtime 변경·누락·symlink·혼합 전환·다른 Doctor 오류는 중단한다. 실제 도서·불변 fingerprint·decision·operation 증거를 바꾸지 않는다.

관리형 복사(`copy_no_clobber`)는 같은 폴더의 숨김 임시 이름(`.fc-partial-*.tmp`)에 쓰고 fsync와 SHA 확인을 마친 뒤에만 최종 이름을 준다. hard link가 없는 볼륨에서는 이름이 비었는지 확인한 뒤 rename한다. SIGINT·SIGTERM으로 중단되면 임시 파일도 지운다. SIGKILL·전원 단절 뒤에는 `.fc-partial-*.tmp`가 남을 수 있지만, 최종 이름에 잘린 도서가 남지는 않는다. 그런 파일은 미완료 operation이 없는 것을 Doctor로 확인한 뒤 지운다. targeted manifest는 symlink(또는 `..`)를 거치는 경로를 거부한다. actual run 준비는 중단돼도 run을 실패로 닫고 manifest를 정리한다. 승인을 claim하기 전에 활성화가 실패하면 그 일회성 승인은 `cancelled`가 되어 재시작 없이 다시 승인할 수 있다. Folderling의 최종 Doctor 자체가 실패해도 run을 실패로 닫는다. 전체 스캔과 DB 스냅숏은 같은 좌표 투영을 쓴다: 권은 `[부, 권]`, 부만 있으면 `[부, null]`, 그 밖(회차·외전 기호·좌표 없음)은 `null`이다. 백업 보존 정리는 lock 전에 본 inode로만 지우고 그사이 archive가 가져간 백업은 건너뛴다. 실행 lock·Doctor의 symlink 검사는 macOS의 `/var`·`/tmp` 별칭만 접어 비교한다. schema 검증은 열·인덱스·trigger와 함께 테이블 선언의 UNIQUE/PRIMARY KEY와 FK도 새 DDL과 대조한다. claim 전 활성화 실패는 그 호출이 검증한 receipt의 run(또는 receipt 없이 현재 승인)만 취소하고, receipt 자체가 무효면 아무 승인도 취소하지 않는다. 이미 세대를 승인한 배포 journal은 그 세대만 마무리한다. 배포 index 복구는 house·확장 사본이 배포 전 값·승인 값·완성할 세대 중 하나일 때만 덮어쓰고, 밖에서 바뀌었으면 `needs_review`로 남긴다. index 세대 검증은 symlink인 `file_index.json`·`file_list.json`·세대 manifest를 거부하고, `scanner.py` CLI는 생성·검증 실패 시 종료 코드 1이다.

Doctor의 활성 파일 검사는 symlink를 따라가지 않는다. 파일이나 상위 폴더가 symlink이면 `unsafe_file_path`, link가 여러 개이거나 다른 사용자 소유면 `unsafe_file_link`다. 관리형 이동·삭제는 원래 단일 link만 받는다. `legacy_unowned_quarantine`은 모든 격리 action(exact·human·user)을 본다.

새 manifest는 공백 없는 JSON으로 기록하되 inventory·생성 후 SHA/identity·파일/부모 fsync를 유지한다. 기존 manifest의 bytes·SHA는 다시 쓰지 않는다. 새 mtime만으로 최신판을 고르지 않는다.

## 인덱스와 generation 게시

Scanner는 legacy `file_list.json` 배열과 분석 메타 `file_index.json`을 생성한다. 파일 index에는 generation ID, `index_generation.json`에는 두 SHA·inventory revision·normalizer·개수를 기록한다. generation manifest가 있는 입력은 ID/hash 불일치를 stale로 차단한다.

파일·디렉터리의 `volume_number`는 부 단독 좌표를 포함해 JSON 배열 또는 null로 투영한다. 메모리의 tuple과 저장 후 list 차이로 정상 snapshot을 stale로 판단하지 않는다.

현재 house 경로 집합·DB identity·분석·index가 맞으면 Folderling은 pre-scan snapshot을 사용하고, 변경 뒤 index는 journal이 갱신한 DB에서 투영한다. 외부 변경이나 parser/index 차이는 전체 Scanner로 fallback한다. 빈 정상 index로 오류를 숨기지 않는다. 단, 투영 직전 Doctor 문제가 이번 actual run의 operation이 바로 그 경로에 게시한 파일의 추가 하드링크(`unsafe_file_link`)뿐이면 링크가 1개로 돌아올 때까지 최대 60초 기다린 뒤 전체 Doctor를 다시 실행한다. 서재를 백업하는 동기화 클라이언트(예: Google Drive 로컬 폴더 백업)가 업로드 중인 새 파일에 링크를 잠시 걸기 때문이다. 다른 문제, 이전 파일, 다른 소유자 파일은 기다리지 않고 그대로 fallback한다.

게시 전 staging JSON을 다시 읽어 검증하고 manifest를 마지막에 게시한다. project·house·선택 extension surface는 이전 세대를 snapshot하고 실패 시 복원한다. persistent deployment journal은 재시작 때 검증된 generation을 미완료 surface에 재게시한다. 외부에서 바꾼 항목은 소유권이 없으므로 덮거나 삭제하지 않는다. rollback 실패 시 backup을 보존한다. 각 파일의 원자 교체는 no-follow이며 목적지 symlink는 차단한다.

Scanner CLI·UI도 house/temp root lock에 참여한다. extension 폴더가 없는 설치에서는 선택 surface로 건너뛴다. 본문 fingerprint를 공개 file index에 저장하지 않는다.

## 코드와 회귀

`backend/decision_store.py`의 `prepare_actual_run`, `assert_manifest_source`, receipt/Doctor와 `backend/fingerprint_payloads.py`, `backend/scanner.py`의 `validate_index_generation`, `backend/file_analysis_repository.py`의 `reconcile_file_metadata`와 `backend/mutation_io.py`의 `FileEvidence`, `evidence_matches`, `inspect_verified_destination`가 주요 검색 지점이다.

관련 회귀: `public_tests/test_backend_safety.py`(transaction 중단, schema 정의 drift, Doctor symlink·hardlink, manifest symlink, URI 문자, WAL 복구, CLI preflight), `test_mutation_io_platform_1_4_15.py`(lock 재진입, 중단된 복사), `test_fingerprint_payloads_1_5_0.py`, `test_fingerprint_payload_migration_1_5_1.py`, `test_fingerprint_payload_safety_1_5_2.py`, `test_index_snapshot.py`, `test_actual_run_validation_1_4_7.py`, `test_mount_device_rebind_1_4_17.py`, `test_manifest_ctime_refresh.py`, `test_copy_ctime_refresh.py`, `test_actual_file_ctime_refresh.py`, `test_queue_reference_ctime_refresh.py`, `test_library_management.py`.
