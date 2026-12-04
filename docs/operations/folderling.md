# Folderling 실행·중단·인수

## 실행 전

경로 설정은 [개발 환경](../development/setup.md#기준-환경), 상태 저장 위치는 [상태 안내](state-maintenance.md#저장-위치)가 기준이다. 기존 운영 DB의 schema·migration 상태를 확인하고, 변경 작업이 끝날 때까지 Finder·편집기·다른 스크립트로 house/temp와 검토·격리 경로를 바꾸지 않는다.

```bash
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py doctor
.venv/bin/python deduplicator.py --pure-plan
.venv/bin/python run_folderling_one_button.py --help
```

`--pure-plan`은 기존 index를 읽는 계획이며 `--rescan`과 같이 사용하지 않는다. 일반 dry-run은 도서 payload는 보존하지만 index/cache/report를 기록할 수 있다. 진입점별 의미를 구분한다.

## 실제 실행

도서 관리 화면 또는 terminal control server의 **Folderling 실제 입고** 버튼 한 번을 실제 파일 변경 승인으로 취급한다. 완료·명확한 실패가 표시될 때까지 중복 요청하지 않는다. wrapper의 안전 처리와 대상은 [입고 사양](../SPEC/intake.md)에 있다.

CLI `run_folderling_one_button.py`도 실제 입고 진입점이며 기본 실행이 dry-run이라고 가정하지 않는다. 평상시 버튼은 Doctor·backup·일회성 enable·actual run을 연결하므로 수동 enable은 필요하지 않다. 직접 관리형 승인 발급이 필요한 복구 작업은 `dedup_recover.py --help`와 현재 계획의 backup·roots를 사용한다.

중복 요청과 Scanner·복구 작업은 같은 roots lock에 참여한다. 현재 일반 macOS unlink API는 최종 identity 검사와 unlink를 하나의 조건부 원자 연산으로 제공하지 않으므로 실행 중 외부 파일 변경을 금지한다.

## 종료 확인

- job/CLI의 실패 수·종료 코드를 확인한다. 부분 실패 exit 2, SIGINT exit 130을 성공으로 보고하지 않는다.
- actual run과 연결된 operation/group이 완료됐고 최종 Doctor가 0인지 확인한다.
- 입고·exact·strong·ordered·review·warning·제외·실패를 구별한다. `needs_review`는 잔여 사람 검토이며 전체 자동 판정 실패와 같지 않다.
- project/house/사용 중인 extension index generation과 SHA가 일치하는지 확인한다.
- dedup JSON은 중복 단계 결과이고 Doctor·backup·index·fatal 오류는 전체 job event/raw log에서 확인한다.
- 변경한 파일 집합과 기존 house 영향은 실제 경로·current fingerprint·journal·필요한 원본 SHA 근거로 따로 확인한다. 일부 stat 대조만 가능한 경우 전체 byte 불변을 주장하지 않는다.

## 중단과 복구

SIGINT 후 run 상태와 Doctor를 읽는다. SIGKILL·전원 종료 뒤에는 자동으로 버튼을 다시 누르지 않는다. startup의 증명 가능한 pre-mutation reconciliation과 변경 증거가 있는 중단을 구분한다.

```bash
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py doctor
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py recover
```

진행 중인 실제 프로세스가 없고 원인을 확인한 뒤, 남은 active/approved run을 취소해야 하는 경우만 `disable --run`을 사용한다. cancelled/failed/finished run의 interrupted operation만 복구할 수 있다. recover preview를 확인하고 승인한 계획에만 실제 복구를 실행한다.

```bash
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py disable --run
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py recover --run
PYTHONPATH=backend .venv/bin/python backend/dedup_recover.py doctor
```

source/destination 교체, root 부모 symlink, 충돌·stale 증거가 있으면 수동 확인하고 파일을 보존한다. backup·manifest·journal을 지워 Doctor를 조용하게 만들지 않는다. `recover --run`의 순서와 lock은 다음과 같다. 각 group은 해당 run root의 lock 안에서 복구한다.
1. 자기 항목을 소유한 group(디렉터리 입고·관리 폴더 생성/이동/채택·폴더 격리)
2. 남은 개별 operation(다시 조회). 폴더 격리 run의 `user_quarantine` 항목은 폴더 group 소유라서 개별 복구하지 않는다. group이 stale/failed로 끝나면 항목은 수동 확인으로 남는다.
3. 묶음 group(`manual_house_cleanup_restore`·`volume_false_series_restore`·`quarantine_cleanup_1_4_4_revalidation`): 자식 operation의 결과로 닫는다. `db_done`이고 자식이 모두 committed이면 committed, 그 밖은 자식 상태를 남긴 `failed`다. 실패한 묶음 작업의 계획은 다시 세운다.

CLI가 실제 run이 없는 id(`purge-<uuid>`)로 lock을 잡을 때도 DB 경로 lock이 아니라 이 DB의 최근 run root lock을 잡는다. 구 schema·미완료 payload migration은 [별도 변환 절차](state-maintenance.md#schema-변환과-rollback)로 해결한다.

## 서버 적용 확인

컨트롤서버의 일반 서버 항목은 이 저장소를 cwd로 사용한다.

```text
command: .venv/bin/python run_library_server.py --server waitress --host 127.0.0.1 --port 9012
health:  http://127.0.0.1:9012/health
url:     http://127.0.0.1:9012/
```

서버는 hot reload하지 않는다. 변경 job·actual run·unfinished operation/group이 없는지 확인한 뒤 승인된 배포에서 도서 관리 서버만 재시작한다. 서비스 관리자의 기존 설정을 사용하며 다른 앱의 PM2/LaunchAgent를 바꾸지 않는다.

적용 후 `/health`의 version·build_commit·build_dirty·schema·migration_state와 실제 DB 읽기를 확인한다. health는 full Doctor가 아니며 UI·Chrome 인수도 별도다. 문서 초기화나 코드 build만으로 운영 재시작·실제 인수 완료를 선언하지 않는다.

WAL 연결 장애 경고가 나타나면 [SQLite WAL 복구](state-maintenance.md#실행-중-wal-연결-장애)의 백업 상태와 컨트롤서버 복구 명령을 사용한다.

## 성능 진단

원버튼의 단계별 시간은 job event의 `performance_metrics`·`dedup_result.performance_metrics`(index 로드·auditor·exact grouping)와 raw log 시각에 있다. 함수 단위로 보려면 서버 runtime 디렉터리(`.dedup_state/library-server/`)에 빈 파일 `profile_jobs`를 만든다. 그동안 시작하는 job마다 cProfile을 걸어 `profiles/<job_id>.prof`와 상위 함수 목록 `profiles/<job_id>.txt`를 남기고, job log에 경로를 적는다. 파일을 지우면 다음 job부터 꺼진다. 재시작은 필요 없다. 프로파일은 실행을 느리게 하므로 측정할 때만 켠다. Python 3.12 이후의 cProfile은 서버의 다른 스레드(웹 요청)도 함께 잰다(3.14에서 확인, 3.9는 job 스레드만). 그래서 3.14 프로파일의 함수별 누적 시간은 섞여 보이고, 단계 시간은 `performance_metrics`로 본다. 시작이 느리면 먼저 결과의 `pre_index_mode`를 본다. `full_scan_fallback`이면 `pre_index_fallback_reason`이 snapshot을 버린 이유다(index가 DB와 다르면 index를 갱신하지 않은 변경 경로가 있었다는 뜻). 서버 밖 측정은 운영 DB의 backup API 사본(저널 `DELETE`)과 `file_index.json` 사본으로 `deduplicator.load_index_entries`·`run_auditor_queue_report`를 부른다(원본 무변경).

## 과거 실기기 증거

비공개 `.local_docs/history/REAL_DEVICE_TEST_CHECKLIST.md`는 당시 NFD/NFC manifest 실패·원본 무변경 확인·후속 house 정리 결과를 보존한 기록이다. 당시 schema·명령·수량은 현행 기준이 아니며, 다음 실행은 위 절차와 [남은 실제 환경 인수](../TODO.md#실제-환경-인수)를 따른다.
