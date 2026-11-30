# 상태 저장·백업·변환

## 저장 위치

경로 override와 기본 root는 [개발 환경](../development/setup.md#기준-환경)의 `FILE_CHECK_*` 설정을 따른다.

| 위치 | 내용·보존 의미 |
| --- | --- |
| state root의 `dedup_decisions.sqlite3` | 상태·사람 판정·복구 journal 원본 |
| `backups/`, `manifests/` | actual 승인·rollback·입력 증거 |
| `reports/`, `audits/` | 관리 계획·결과·실자료 감사 근거 |
| state root의 `content_maps.sqlite3` | 본문 내용 지도 cache(raw SHA 키). 증거가 아니며 지우면 다시 읽어 만든다([3단계 설계](../design/stage3-sweep.md#내용-지도-content-map-2026-12-01-결정)) |
| `cold_archive/backups/` | 검증 gzip 객체와 raw/압축 hash metadata |
| `.dedup_state/library-server/` | persistent job/event/log·appearance/preset |
| project의 `file_list.json`, `file_index.json`, `index_generation.json` | Scanner·DB projection의 호환 surface |
| project의 `.index_generations/`, deployment journal | generation staging·중단 배포 증거 |
| project의 `success.log`, `fail.log`, `warning.log` | 입고 결과·오류 산출물 |
| temp의 `dedup_logs/`, `trash_bin/` | 보고서·사람 큐·복구 가능한 격리 |
| temp의 `review_actions/house/`, `delete/` | 명시 사용자 검토 입력 |
| temp의 `.volume_group_staging/` | 승인된 분권 작업 staging |
| house와 `extension/`의 배포 index | 같은 generation의 조회용 사본 |

상태/도서/산출물·인증 정보는 Git 제외다. 실제 운영 경로 목록과 audit 본문·DB는 공개 문서로 이동하지 않는다. 위 runtime 경로는 실행기 호환을 위해 유지한다. 기술적 schema·identity·generation 계약은 [상태 사양](../SPEC/state-and-index.md)이 원본이다.

## SQLite backup과 retention

상태 변경 작업은 검증 SQLite online backup을 만든다. backup은 숨김 임시 이름에 쓰고, DELETE journal 모드로 바꿔 혼자 열리는 파일로 만든다. 무결성 검사와 fsync를 마친 뒤 최종 이름을 준다. 중단된 backup은 신뢰할 이름을 남기지 않는다. 오래된 backup 정리는 `.state_archive.lock`을 기다리지 않고 시도하며, cold archive가 실행 중이면 이번 정리를 건너뛴다. 삭제는 폴더 descriptor 기준으로 같은 inode·단일 link일 때만 한다. 최신 backup은 작업 종류와 관계없이 공용 retention의 최신 10개를 유지한다. approved/active actual run·unfinished operation/group·migration rollback/legacy evidence가 참조하는 backup은 추가 보호한다. symlink·여러 hardlink 파일은 자동 제거하지 않는다. 보호 계산은 `decision_store.protected_state_backup_paths`, 정책은 `prune_state_backups`가 기준이다.

완료 run의 오래된 backup을 hot retention이 직접 지우는 기존 정책과 cold archive는 아직 하나의 장기 수명주기로 통합되지 않았다. 과거 actual_runs 참조가 반드시 hot 실파일로 남는다고 가정하지 않는다. 참조 schema·복원 조회 없는 일괄 보호/참조 재작성/삭제는 하지 않는다. [남은 설계](../TODO.md#보류된-설계와-계측)를 따른다.

DB·WAL/SHM·과거 fingerprint/pair·manifest를 용량만 보고 삭제하거나 임의 VACUUM하지 않는다. 기존 manifest를 공백 제거 목적으로 다시 쓰지 않는다. 감사 샘플 정리는 원본 hash/size·현재 DB 참조·보존 사본·복원 경로·인접 evidence를 별도로 증명한 정확한 계획이 필요하다. 저장 절감으로 실행/복원 성능·안정성을 희생하지 않는다.

## 실행 중 WAL 연결 장애

도서 관리 서버가 열어 둔 SQLite WAL 파일이 사라지거나 다른 파일로 바뀌면 `/health`가 `wal_disconnected`와 HTTP 503을 반환한다. 도서 관리 화면에 복구 상태가 표시되고, 컨트롤서버에는 health 실패와 도서 관리 로그가 남는다. DB 조회와 변경 요청은 중단되며 작업 이력 조회와 대기 작업 취소는 가능하다.

서버는 실행·대기 작업이 없고 라이브러리 lock을 획득하면 기존 SQLite 연결에서 최신 커밋을 복구용 백업으로 저장한다. `.dedup_state/wal-recovery/` 아래의 `recovery.json`과 SQLite 사본이 현재 DB의 경로·파일 identity·SHA에 연결된다. 스냅샷의 무결성·스키마 검증에 성공하면 화면에 백업 상태가 표시된다. 작업이 진행 중이면 완료까지 기다린다. 백업이 실패하면(예: 외부 CLI가 잠시 DB를 잡음) 5초·30초·2분·10분 간격으로 다시 시도한다. `/health`에 `attempts`·`last_error`·`will_retry`가 표시되며, 마지막 시도까지 실패하면 `failed`로 남는다. 서버가 WAL 파일 없이 시작했어도 DB 본체의 교체(`database_path_changed`)는 감지한다. 일시적인 stat 오류는 그 회차의 판정을 건너뛸 뿐 장애로 보지 않는다.

백업이 준비되면 다음 명령으로 확인한다. `--apply`는 로컬 컨트롤서버의 `book_check`를 정상 종료한다. 종료 시 도서 관리 서버는 기존 SQLite 연결을 닫아 WAL을 반영한다. Doctor와 복구용 백업의 테이블 대조를 통과하면 컨트롤서버로 다시 시작하고 `/health`를 검증한다.

```bash
PYTHONPATH=backend .venv/bin/python tools/recover_library_wal.py
PYTHONPATH=backend .venv/bin/python tools/recover_library_wal.py --apply
```

정상 종료 후 데이터 대조에 실패하면 서버는 중지 상태이며, 출력에 표시된 스냅샷과 현재 DB를 보존한 채 복원 대상을 확인한다. DB 본체의 교체나 강제 종료는 별도 복구 작업이다. `/health`의 일반 I/O 오류는 원인을 먼저 확인한다.

## 미참조 backup cold archive

`backend/state_archive.py`는 현재 모든 actual backup 참조와 approved backup에서 미참조인 backup만 대상으로 한다. 최신 미참조 2개와 migration evidence를 보존한다. approved/active run·unfinished operation/group이 있으면 시작하지 않는다.

```bash
PYTHONPATH=backend .venv/bin/python backend/state_archive.py plan
```

plan은 source identity·개수·byte·목적지·SHA를 고정한다. apply는 승인된 `--confirm-count`와 `--confirm-plan-sha256`을 요구하고 lock 안에서 같은 계획을 다시 확인한다. no-follow 단일-link 원본의 SQLite integrity·SHA, gzip/raw hash와 fsync된 durable metadata를 검증한 뒤 writer transaction에서 참조·identity를 재확인하고 source를 소비한다.

archive/restore는 고정 directory FD로 publish·fsync·검증하며 관리 root symlink 교체를 외부 쓰기로 따라가지 않는다. gzip만 남은 중단도 원본/raw bytes 동등성과 no-follow 증거가 있을 때만 재개한다. restore는 metadata의 raw SHA를 명시 승인하고 압축 hash·raw hash·크기·SQLite integrity를 확인한 뒤 원래 backup 경로에 no-clobber 복원한다. cold 객체는 남기고 reports에 결과를 보존한다.

archive는 명시 유지보수이며 자동 필수 절차가 아니다. gzip 복원에는 압축 해제 비용이 있으므로 성능 tradeoff 없는 절감 요청에서 자동 선택하지 않는다. 현재 완료 범위는 미참조 backup tier이며 manifest/report 압축이나 과거 fingerprint/pair archive까지 완료됐다고 말하지 않는다.

## Schema 변환과 rollback

payload migrator는 schema 17/18을 19로 올린 뒤 같은 writer transaction에서 19→20 격리 파이프라인 단계까지 적용하는 별도 진입점이다. schema 19 DB는 아래의 `migrate_quarantine_pipeline.py`로 20이 된다. 17 미만은 호환되는 staged upgrader가 먼저 필요하며 routine server/Folderling/catalog startup은 자동 변환을 거부한다. 이미 20인 정상 DB는 재변환하지 않는다.

계획부터 source writer epoch, root lock, active/approved·unfinished 차단, integrity/FK/Doctor·공간·build provenance를 확인한다. schema 18은 보존된 schema 17 backup으로 각 fingerprint의 원 anchor ID/hash를 대조해야 한다. 경로는 실제 검증한 증거로 바꾼다.

```bash
PYTHONPATH=backend .venv/bin/python backend/migrate_fingerprint_payloads.py --legacy-anchor-backup '/local-only/path/verified-v17.sqlite3'
# 위 계획을 확인하고 변환을 승인한 뒤에만 --run을 추가
```

정식 변환은 clean checkout을 요구한다. `--allow-dirty`는 명시 승인한 긴급 source에서만 쓰며 전체 diff SHA를 보고서에 기록한다. `--reapply`는 rollback된 DB와 stale journal을 확인한 재적용에만 사용한다.

logical commit 뒤 report 검증까지 migration gate가 공용 transaction·writer·server startup을 막는다. 실행 중 health는 maintenance/503이다. journal은 preparing → prepared → logical_committed → compacted → verified → reported 상태를 fsync하고 DB marker/report SHA/build commit·dirty/source SHA를 연결한다. 중단 후 같은 명령으로 재개한다. commit 전 writer epoch가 끊기면 과거 backup을 그대로 믿지 않고 current snapshot으로 새 rollback evidence를 만든다.

공간 계산은 main/WAL/rollback journal·SQLite extent, backup·migration WAL·VACUUM·margin을 포함한다. WAL checkpoint busy도 실패이며 공간 오류를 무시하거나 backup/gate를 지우지 않는다. DB path별 journal을 사용하고 reported 결과도 현재 DB marker/digest/report SHA와 일치해야 재사용한다.

rollback은 writer를 중지하고 선택 backup의 integrity/SHA와 schema를 검증한 뒤 관리형 복원 절차로 원 DB에 복원한다. schema 19에는 1.5.1 이상 호환 writer, 18에는 1.5.0, 17에는 1.4.24 세대를 조합한다. backup·manifest·report·journal과 payload FK/ID는 보존한다. [1.5.0](../history/update_1.5.0.md), [1.5.1](../history/update_1.5.1.md), [1.5.2](../history/update_1.5.2.md)는 당시 변환 기록이다.

### schema 19 → 20 (격리 정리 파이프라인)

`backend/migrate_quarantine_pipeline.py`는 테이블·trigger·인덱스 추가와 backfill만 한다. 기존 operations·fingerprints·files·decisions·review_items와 파일은 바꾸지 않으며, 사후 검증이 이 표들의 행 수와 최대 operation ID를 계획과 대조한다.

```bash
PYTHONPATH=backend .venv/bin/python backend/migrate_quarantine_pipeline.py
# 계획(읽기 전용)의 blockers가 비었는지 확인하고 변환을 승인한 뒤에만 --run을 추가
```

- **계획**: `--run` 없는 계획은 `mode=ro` 연결로 읽어 WAL을 checkpoint하거나 바꾸지 않는다.
- **차단 조건**: schema가 19가 아님, integrity/FK 실패, schema 19 Doctor(파일 identity 포함) 이슈, approved/active actual run, 미완료 operation/group, 미완료 payload gate, 공간 부족(DB extent×2+256MiB), build provenance(dirty면 `--allow-dirty` 필요).
- **실행**: root lock 아래 `BEGIN IMMEDIATE`를 계획부터 commit까지 유지한다. 검증된 backup(`backups/before_quarantine_pipeline_v20_<id>.sqlite3`, rollback-journal 모드, integrity·FK·schema 19·행 수 대조) 뒤에 DDL과 backfill을 하고, DB settings에 `quarantine_pipeline_migration_*` marker(backup 경로·SHA, build)와 writer gate(`quarantine_pipeline_migration_gate`)를 같은 transaction에 남긴다. gate가 있는 동안에는 공용 transaction·writer·server startup·health가 막힌다(maintenance/503). 사후 Doctor·FK·행 수와 projection(모든 committed 격리에 item, 미처분 item에 근거)을 확인하고, report SHA를 marker에 기록한 뒤 gate를 지운다.
- **commit 전 구조 검증**: DDL·backfill 뒤 commit 전에 같은 transaction에서 schema 20 전체 구조(기존 schema 19 객체 포함)와 payload 저장소를 검증한다. 실패하면 rollback되어 DB는 19 그대로이고 gate도 남지 않는다.
- **backup 보호**: marker의 `quarantine_pipeline_migration_rollback_backup`과 `before_quarantine_pipeline_v20_*.sqlite3`는 backup retention과 cold archive의 보호 대상이다. backup은 writer epoch마다 따로 만든다(`..._<id>.sqlite3`, `..._<id>_e2.sqlite3` …). commit 전 재개는 미완성 `.partial`만 지우고 끝난 backup은 지우지 않는다. commit 뒤 journal 기록 전에 중단되고 운영자가 그 backup으로 19를 복원한 경우에도 원 backup이 남는다(journal `previous_backups`).
- **journal**: `reports/quarantine_pipeline_migration_v20_*_journal.json`이 preparing → prepared → logical_committed → verified → reported를 fsync한다. commit 전 중단은 DB가 19 그대로이며, 재실행이 새 writer epoch로 backup을 다시 만든다. commit 뒤 중단은 같은 명령이 검증·보고를 마친다. rollback 뒤에는 `--reapply`로만 stale journal을 보관하고 다시 적용한다.
- **backfill**: committed `user_quarantine`·`exact_quarantine`·`human_quarantine` 전부에 `quarantine_items`와 최초 이벤트(`actor=migration`)를 만든다. 상태는 자식 operation(purge → `purged`, restore → `restored`), purge 재검증 → `cleared`, 폴더(`user_approved_discard` → `cleared`, `AI_followup_originals` → `hold_merge`), 계보 단절 → `blocked`, 그 밖 → `pending_ai`이다. 처분되지 않은 항목에만 `quarantine_evidence`를 `review_items`·`pair_cache`에서 채운다(기계 근거가 있으면 `backfilled`, 없으면 `missing`, exact는 `exact_raw_sha256`). 기존 `review_items.evidence_json.ai_review_assessment`는 행마다 `ai_assessments`(`verdict=legacy_route`, 원 disposition 보존)로 복사한다. 변환 시점의 최대 decision·operation ID를 `settings.quarantine_pipeline_cutoff`에 남긴다. 이 이하가 패치 이전 기록이다(결정 사항 6). 새로 만든 schema 20 DB는 `{decision_id: 0, operation_id: 0}`으로 시작한다(모든 기록이 패치 이후).
- **rollback**: writer를 멈추고 marker의 backup을 integrity/SHA·schema 19로 검증한 뒤 관리형 복원 절차로 되돌린다. schema 19에는 이 변경 이전 세대의 writer를 조합한다. schema 20 writer는 19 DB를 거부하고, 19 writer는 20 DB의 fingerprint 추가 trigger에서 거부된다.

#### 운영 전환 순서

1. **리허설**: 운영 DB의 backup API 사본으로 계획 → `--run` → schema 20 검증(`validate_schema`, Doctor, projection) → `queue` → 빈 판정 batch로 `assess`(plan은 cleanup batch가 있어야 한다) → `plan`까지 실행한다.
   - 사본의 `files`는 운영 경로를 가리키므로 Doctor와 `queue`는 운영 파일을 읽기 전용으로 stat·hash한다. 리허설 중 운영 쓰기가 있으면 Doctor가 실패할 수 있다.
   - `--house`/`--temp`는 root lock과 actual run 경로일 뿐이다. 사본에 대한 `--run`의 lock은 분리된 빈 디렉터리로 잡는다.
   - `plan --house`에는 실제 house 경로를 준다. 미리보기는 읽기 전용이며, 분리 경로를 주면 복원·교체가 `keep_outside_house`로 차단된다.
   - 사본에서는 `apply`를 실행하지 않는다.
2. **writer 중지**: 서버(`book_check`)의 진행 중 작업을 비우고 서버·Folderling·카탈로그 등 이 DB를 여는 프로세스와 자동 재시작(pm2)을 멈춘다. 이미 열려 있는 schema 19 writer는 새 gate를 읽지 못하므로, 프로세스를 띄워 둔 채 변환하지 않는다. approved/active run과 미완료 operation/group이 없어야 한다.
3. **Doctor**: 계획이 schema 19 Doctor(파일 identity 포함)를 실행한다. 활성 파일·관리 폴더의 device drift가 Doctor에 나오면 schema 19 빌드의 원버튼 rebind를 먼저 거친다. 비활성 격리본의 기록 `st_dev` drift는 Doctor가 아니라 `queue`의 `execution_notes`로 나오며 변환을 막지 않는다. 관리형 영구 삭제는 inode·크기·mtime·SHA가 같고 격리 폴더와 run의 temp root가 모두 현재 device일 때만 그 drift를 받아들인다(1.4.4 재검증 격리본도 같은 조건).
4. **계획과 승인**: 변환은 커밋된 clean checkout(schema 20 릴리스 커밋)에서 실행한다. dirty tree는 `build_provenance`로 차단된다(`--allow-dirty`는 명시 승인한 긴급 경우만). writer가 멈춘 상태에서 계획의 blockers·build를 확인하고 승인한다. schema 19 구조·payload 결함은 계획 단계의 Doctor가 `doctor:schema:<내용>`으로 보고한다. `--run`은 실행 시 계획을 다시 만든다. 승인과 실행 사이에 쓰기가 있었다면 계획부터 다시 본다.
5. **실행·인수**: `--run` 뒤 report·backup SHA·projection과 gate 해제를 확인하고 schema 20 빌드의 서버를 시작한다. `/health`의 build commit·schema·migration 상태와 실제 조회를 확인한 뒤 Folderling을 다시 허용한다.
6. **rollback 분기**:
   - commit 전 실패: DB는 19 그대로다. 원인을 고치고 같은 명령으로 재시도한다(새 epoch backup, 이전 backup 보존).
   - commit 뒤 보고 실패: writer를 계속 막은 채 같은 명령으로 재개한다.
   - 19로 되돌리기: schema 20 writer에 작업을 허용하기 **전에** 결정한다. 모든 프로세스를 멈추고, journal·report·backup을 보존한 채 backup의 SHA와 schema 19를 확인한다. 운영 DB의 `-wal`·`-shm`은 보관 디렉터리로 옮긴다(복원본 옆에 schema 20의 WAL을 남기지 않는다). 그 뒤 backup을 DB 경로에 복사하고 schema 19 빌드로만 연다.
   - 복원 뒤 다시 변환: journal이 `logical_committed`·`reported`이면 `--reapply`가 있어야 stale journal을 보관하고 새로 시작한다. `prepared`이면 같은 명령이 새 epoch로 진행한다.
   - 쓰기를 연 뒤의 rollback은 DB 복원과 함께 파일·journal 대조가 필요하다.

2026-11-29 운영 DB 사본(backup API 복제, 운영 파일 무변경)에서 실행한 결과: 약 15초, 격리 operation 24,483건 → item 24,483건(purged 24,378 · restored 42 · cleared 25 · hold_merge 17 · pending_ai 21), 근거 63건(backfilled 45 · missing 18), legacy AI 판정 383행(308쌍과 상속 사본), Doctor 0건. 2026-12-01 운영 DB에 `890106b`(clean) 빌드로 적용했다: 사본 리허설과 같은 수치, 사후 Doctor·FK 0건, journal `reported`, gate 해제. 이어서 도서 관리 서버를 컨트롤서버로 시작해 `/health`(build `890106b`, schema 20, migration `complete`)와 대시보드·격리 조회를 확인했다.

일반 interrupted file/group 복구는 [Folderling 운영](folderling.md#중단과-복구)을 따른다.
