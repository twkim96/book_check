# 코드 구조와 소유권

## 실행기와 데이터 흐름

루트 `.py` 호환 실행기는 `backend/` 구현을 top-level application module로 로드한다. 기존 컨트롤서버·`.command` 경로를 유지하기 위한 계층이며 새 기능은 해당 backend를 수정한다. `backend.*` package import를 별도 지원한다고 가정하지 않는다. 동일 구현이 두 module identity로 로드되면 process-local lock·receipt·recovery registry가 갈릴 수 있다.

```text
Scanner → files/file_analysis → file index generation
Folderling wrapper → 승인/backup/manifest
  → auditor/cache → managed mutation → 입고/시리즈 → DB projection/index → Doctor
file_analysis → platform catalog → catalog API / 단방향 Google Sheet
index → Chrome 로컬 다운로드 검색
```

## 주요 변경 영역

| 영역 | 소유 코드·검색 지점 |
| --- | --- |
| 경로·파일명 | `project_paths.py`, `normalizer.py` |
| 스캔·인덱스 | `scanner.py`: `_VerifiedHouseInventory`, `validate_index_generation` |
| 후보·본문 | `duplicate_auditor.py`, `text_preview.py`, `epub_review_context.py`, `dedup_episode_relation.py` |
| 사본 선택·본문 후보 회수 | `copy_selection.py`의 동일성 이후 선택/복구 근거, `content_recall.py`의 후보 전용 스케치 |
| 자동 이동·입고 | `deduplicator.py`, `dedup_mutations.py`, `folderling.py`, `run_folderling_one_button.py` |
| 사람 판정·복구 | `dedup_decisions.py`, `dedup_recover.py`, `restore_suspects.py`, `review_actions.py`, `review_batch.py`(승인된 AI 검토 배치: 결정·버림·입고·합본), `review_evidence.py`(배치용 읽기 전용 근거·분류·합본 시험·배치 초안, [AI 작업 도구](../operations/ai-review-tools.md)), `representative_handover.py`(버림·합본에서 관리 대표가 남길 사본에 역할을 넘기는 규칙과 이전 둘 다 유지 판정 조회) |
| 격리 정리·서재 sweep | `quarantine_review.py`(CLI), `quarantine_cleanup.py`(2단계 격리 정리), `stage3_sweep.py`(후보 목록), `stage3_hold.py`(3단계 보류 강등), `merge_candidates.py`(합본), `content_map.py`(내용 지도), `stage3_cleanup.py`(예전 3단계 실행 경로) |
| 제목 교정 | `title_review.py`, `title_review_mutations.py`, `title_cleanup_*` |
| 시리즈 | `volume_review.py`, `volume_group_mutations.py`, `volume_false_series_restore.py`, `bare_volume_context.py` |
| 웹 provider·job | `library_server.py`, `library_jobs.py`, `library_services.py`, `library_catalog.py`, `library_review.py` |
| 도서·폴더·work 관리 | `library_explorer.py`, `library_management.py`, `library_organize.py`, `library_work_management.py` |
| 보고서·테마 | `library_reports.py`, `dedup_report_format.py`, `library_appearance.py` |
| 외부 카탈로그 | `platform_catalog.py`, `run_platform_catalog.py`, `platform_sheet_export.py`, `genre_flattening.py` |
| UI·확장 | `library_frontend/src/`, `extension/` |

표의 Python 이름은 `backend/` 기준이다. 상세 동작과 관련 회귀는 [사양 인덱스](../SPEC.md)에 있다.

## 상태 저장소 경계

- `state_schema.py`: schema version·DDL·필수 table/view. import만으로 DB를 열지 않는다.
- `state_repository.py`: connection·schema migration/validation·transaction·canonical DB path.
- `file_analysis_repository.py`: current/stale 파일명 분석·contextual bare-volume·catalog rekey·projection.
- `volume_policy.py`: 권·부·회차·외전 좌표와 호환성의 단일 구현.
- `decision_store.py`: 호환 facade와 actual run·backup/manifest·operation·recovery·Doctor·review/decision 상태 머신.
- `mutation_io.py`: descriptor·SHA·no-follow identity·root lock·copy/verify/consume. 별도 중복 identity 모듈을 만들지 않는다.
- `fingerprint_payloads.py`: canonical anchor 객체·ref·codec 검증. `migrate_fingerprint_payloads.py`는 별도 승인 변환 진입점.
- `quarantine_review.py`: 격리 정리 2단계의 읽기 전용 `queue`·`packet`. `quarantine_pipeline.py`: schema 20 근거·item 상태·AI 판정 기록 primitive(호출자 transaction). `migrate_quarantine_pipeline.py`: schema 19→20 별도 승인 변환 진입점. `quarantine_cleanup.py`: `assess`·`plan`·`apply`(실행은 `library_management`의 관리형 경로에 위임하며, `apply_preferred_copy`는 기존 교체 단계의 조합). [격리 정리 파이프라인](../design/quarantine-review-pipeline.md) 참고.

추출 계층은 `decision_store`를 역으로 import하지 않는다. 기존 `decision_store.*` facade와 validation/analysis hook의 호환을 유지한다. 정책 모듈은 기존 bare-volume·episode-relation 역할과 중복하지 않는다. 전체 backend를 읽는 대신 변경 영역과 그 의존 계약부터 확인한다.

## 소스·산출물·과거 기록

현재 문서는 [SPEC](../SPEC.md)과 [TODO](../TODO.md)에서 찾는다. 공개 릴리스 기록은 [과거 이력](../history/INDEX.md), 개인 계획·운영·실기기 기록은 Git-ignored `.local_docs/history/`로 분리한다. 과거 문서의 명령·상태·고정 ID를 현재 실행 지침으로 사용하지 않는다.

`backend/`, 루트 호환 실행기, `public_tests/`, React 소스와 `extension/`은 소스다. Node 의존성·frontend dist·index generation·DB·로그·확장 배포 index는 산출물이며 Git 제외다. 위치·보존 계약은 [운영 상태 안내](../operations/state-maintenance.md#저장-위치)에 있다.

`tools/legacy/`는 현재 제품이 import하지 않는 과거 감사·제한 도구다. [도구별 제한](../../tools/legacy/README.md)을 따르며 고정 ID runner를 신규 cleanup 엔진으로 복사하지 않는다. 공개 테스트는 `public_tests/`; 로컬 `tests/`와 실데이터 fixture는 개발/공개 기준에서 구분한다.
