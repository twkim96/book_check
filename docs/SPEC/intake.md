# Folderling 입고

## 실행 흐름과 승인

`run_folderling_one_button.py`가 공용 house/temp root lock 아래 Doctor, 검증 SQLite backup, 일회성 actual 승인, Folderling, 종료 검사를 연결한다. Folderling의 전체 단계는 사전 검사 → 본문 감사 → 파일 입고 → 시리즈 정리 → 인덱스 갱신 → 최종 검사다. [실행·복구 절차](../operations/folderling.md)는 별도로 관리한다.

actual 승인은 run ID·DB·house/temp root·backup SHA에 묶인다. activation은 backup과 입력 manifest의 SHA·identity를 저장하고 gate를 닫는다. mutation은 active run의 승인 inventory 또는 같은 run에서 증명한 committed destination만 사용한다. backup·manifest 교체나 승인 밖 입력은 파일 operation 전에 차단한다.

manifest는 canonical `actual-UUID`/claim UUID를 사용해 고정된 관리 디렉터리의 단일 leaf로 생성한다. 디렉터리는 현재 UID·`0700`, 파일은 owner-only다. 생성 FD를 commit 이후 pathname 확인까지 유지하고 같은 FD에서 hash·JSON 검증·fsync를 수행한다. ctime을 제외한 변경 판단은 [상태 계약](state-and-index.md#identity와-ctime-보정)을 따른다.

## 대상과 충돌

- 지원 도서는 `.txt`, `.epub`, `.pdf`이며 기준은 `normalizer.SUPPORTED_EXTENSIONS`다.
- `warning`, `trash_bin`, `dedup_logs`, `_최근`, 숨김 관리 폴더와 `review_actions/house|delete`는 일반 입력·보유 인덱스에서 제외한다.
- legacy `pass/`와 P/D 파일명 마커는 입고 승인이나 중복 우회 입력이 아니다.
- 이동은 no-follow identity 검증과 no-clobber copy → SHA 검증 → source 소비 → journal 반영을 사용한다. 부모 symlink로 승인 root를 벗어나거나 기존 항목이 있으면 덮어쓰지 않는다.
- queue/quarantine 이름은 끊어진 symlink까지 포함한 파일시스템 점유와 활성·비활성 DB `canonical_path` 점유를 함께 확인한다. 필요한 suffix는 이 격리 목적지에서만 사용하며 사용자 지정 house 목적지를 자동 변경하지 않는다.
- 새 temp 판본이 기존 house 대표를 대체하면 새 파일 입고와 대표 관계 이전을 먼저 끝내고 기존 파일을 격리한다. 자동 판정은 [중복 정책](duplicate-policy.md)을 따른다. 사본 선택에서 AI·합본 검토가 필요하거나 신규 파일이 여러 관리 대표본과 일치하면 일반 입고를 보류한다. 보류 파일이 폴더 안에 있으면 디렉터리 단위 입고도 보류한다.
- 순수 temp-temp exact는 처음부터 house keep이 있다고 가정하지 않는다. 같은 run에서 사본 하나가 journal 입고된 뒤 현재 raw SHA와 manifest를 재검증했을 때만 나머지를 격리한다.
- 기존 작품의 같은 좌표에서 내용이 다른 신규 파일은 `warning/volume_coordinate_conflicts`로 journal 보류한다. 같은 batch의 겹치지 않는 신규 권은 계속 입고할 수 있다. PDF/EPUB 병행 형식 예외는 [시리즈 사양](titles-and-series.md#병행-포맷과-좌표-충돌)을 따른다.

## 같은 house 경로 재입고

같은 actual run에서 기존 파일을 검토함으로 옮긴 뒤 새 파일을 원래 house 경로에 입고할 수 있다. 후속 정리는 시작 manifest에 그 경로의 옛 identity가 있어도, 같은 run의 committed 입고·현재 활성 house file ID/경로·dev/inode/size/mtime·destination SHA가 모두 맞으면 새 파일을 승인한다. 단순 stale 경로·기록 없는 외부 교체·미완료 입고는 승인하지 않는다. queue 경로 재사용도 같은 run의 committed queue 이동·현재 활성 queue file ID와 destination 증거에 묶인다.

제목 교정으로 house에서 temp에 되돌린 과거 file row는 `.dedup_state/retired_paths/<file_id>/...` 가상 경로에 보존한다. 원 operation·fingerprint의 실제 과거 경로는 유지한다.

입고 전 DB 경로 점유를 검사해 committed 제목 requeue로 증명된 tombstone만 은퇴시킨다. 출처가 불명확한 점유자는 source를 보존하고 차단한다. `fs_done` 복구가 입고를 확정하려면 destination inode·size·mtime·SHA와 journal, 경쟁 행의 requeue 이력이 모두 맞아야 한다.

## 디렉터리·unpack·최근 입고

디렉터리 입고는 사전 no-follow inventory의 상대 경로·identity·SHA·목적지를 `directory_house_ingest` group에 기록하고 자식 입고 operation을 연결한다. 재실행은 이전 group이 committed한 destination과 DB 경로가 그대로인 파일만 재사용한다. 새로 추가·변경된 입력, 변조된 destination, symlink는 자동 합치지 않는다. 빈 하위 shell은 도서 의미 데이터로 복제하지 않고 모든 승인 파일이 처리된 뒤 정리한다. OS가 폴더마다 만드는 메타데이터 파일(`.DS_Store`, `._*`, `Thumbs.db`, `desktop.ini`, `Icon\r`, `.localized`)은 inventory·등록·이동 대상이 아니며, group이 committed된 뒤 원본 폴더에서 지운다(Finder가 다시 쓰면 등록 파일의 identity가 바뀌어 Doctor가 막히기 때문이다). 표지 이미지 같은 그 밖의 부속 파일은 계속 함께 등록·이동한다. OS 메타데이터만 남은 폴더는 빈 폴더로 정리하고, commit 뒤 정리는 group이 기록한 원본 폴더 identity가 그대로일 때만 한다. 제목 교정 충돌 보관함(`title_cleanup_collision_N`)은 지원 도서를 풀어 입고하되, 그 밖의 파일이 남아 있으면 폐기하지 않고 폴더째 보존(`kept_non_book_files`, 검토 필요)한다. 하드 링크를 쓸 수 없는 볼륨에서는 커널의 원자적 no-replace rename(macOS `RENAME_EXCL`, Linux `RENAME_NOREPLACE`)으로만 게시하고, 그것도 없으면 실패한다.

`txt_temp/unpack`과 legacy `___*`는 포장 폴더를 유지하지 않고 지원 도서를 개별 입고한다. 지원 파일이 모두 이동·격리되고 symlink와 inventory 검증을 통과한 wrapper의 비지원 JPG·ZIP 등은 영구 폐기한다. 복구용 quarantine은 만들지 않는다. 관찰 뒤 들어온 항목은 지우지 않으며, 부분 실패 시 이미 삭제한 건수·byte와 오류를 기록한다. 재사용할 `unpack` 루트는 유지한다.

물리 `_최근` 링크 기능은 폐기했다. 일반 입고·중복 정리·검토 후속 처리에서 링크를 만들거나 재지정하지 않고, 기존 슬롯도 입고를 차단하지 않는다. 과거 호출자를 위한 helper는 아무 파일도 바꾸지 않는 호환 함수로 유지한다. 기존 `_최근`은 스캔 제외 규칙을 유지하며 자동으로 삭제하지 않는다. 운영 폴더를 정리할 때는 도서 원본과 링크를 구분해 승인된 보관 절차를 사용한다.

DB와 committed 입고 journal을 이용한 웹의 논리적 최근 입고 화면은 [TODO](../TODO.md#보류된-설계와-계측)에 남아 있으며 아직 구현하지 않았다.

## 완료·실패·중단

부분 입고나 인덱스 실패는 run `failed`, CLI exit 2로 기록한다. SIGINT는 사용 전 승인을 `cancelled`, 활성 run을 `failed`로 닫고 exit 130을 반환한다. 성공은 최종 Doctor와 unfinished operation/group까지 확인한다. 검토가 남은 `needs_review`는 파일 처리 실패와 구분한다.

캐시 쓰기만 진행한 auditor와 non-cache review 변경을 구분하고, journal 밖 side effect 전에 actual mutation marker를 영속화한다. 재시작은 명시 run ID·claim·job event가 한 run으로 합의할 때만 연결한다. 모순되거나 mutation evidence가 있으면 추정 복구하지 않는다.

## 코드와 회귀

- 진입점: `backend/run_folderling_one_button.py`, `backend/folderling.py`, `backend/dedup_mutations.py`, `backend/review_actions.py`
- 증거·group·recovery: `backend/decision_store.py`, `backend/mutation_io.py`
- 회귀: `public_tests/test_backend_safety.py`, `test_legacy_canonical_path_recovery.py`, `test_folderling_unpack.py`, `test_review_followup_1_3_7.py`, `test_folderling_volume_auto.py`, `test_strong_review_convergence_1_4_17.py`
