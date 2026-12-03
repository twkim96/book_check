# 현재 사양

현재 checkout의 코드와 테스트를 기준으로 기능별 계약을 관리한다. 실행 중인 서버·설치된 확장이 같은 코드인지, 실기기 인수까지 끝났는지는 별도 증거가 필요하다. 남은 확인은 [TODO](TODO.md)에 있다.

## 기능별 안내

| 변경 영역 | 사양 | 주요 내용 |
| --- | --- | --- |
| Folderling 입고 | [입고](SPEC/intake.md) | actual run, 파일·폴더 입고, 충돌, unpack, 최근 입고 |
| 중복·판본·리뷰 | [중복 판정](SPEC/duplicate-policy.md) | exact, TXT 포함·순서형 비교, EPUB, 자동/수동 경계 |
| 제목·권별 묶음 | [제목과 시리즈](SPEC/titles-and-series.md) | normalizer, 수동 교정, 숫자 권 문맥, 시리즈 폴더 |
| 상태·인덱스 | [상태와 인덱스](SPEC/state-and-index.md) | 불변 fingerprint, schema, cache, generation 배포 |
| 웹 관리 | [도서 관리 화면](SPEC/library-ui.md) | 탐색·관계·폴더 관리, 대기 job, 보고서, 테마 |
| 플랫폼 DB | [플랫폼 카탈로그](SPEC/platform-catalog.md) | 수집 대상, stored-ID, CAS, 실패 보존·재개 |
| 일반도서 서지 | [일반도서 메타데이터](SPEC/platform-catalog.md#일반도서-메타데이터) | EPUB·서점 수집, 별도 이력, 판본 확인 |
| Chrome | [확장](SPEC/chrome-extension.md) | 사이트 제목 검색, 선택 모달, 점진적 웹 정보 표시 |

## 개발·운영·연동

- [개발 환경과 검증](development/setup.md), [코드 구조와 소유권](development/architecture.md)
- [Folderling 실행·중단·인수](operations/folderling.md), [사람 검토·복원·삭제](operations/review.md)
- [AI 직접 검토 운영](operations/ai-review.md): 읽기 전용 후보 확대·원문 검토·계보·합본 검증과 승인된 후속 실행
- [AI 작업 도구](operations/ai-review-tools.md): 다른 세션·에이전트가 2·3단계 정리를 이어받는 CLI 실행서(근거·분류·합본 시험·배치 초안·재개)와 기준 수치
- [상태 저장·백업·cold archive·schema 변환](operations/state-maintenance.md)
- [플랫폼 서비스](integrations/platforms.md), [Google Sheet](integrations/google-sheet.md), [로컬 API](integrations/library-api.md)

## 설계와 예정 절차

- [격리 정리 파이프라인 재설계](design/quarantine-review-pipeline.md): 입고 점검·격리 정리·정기 sweep의 3단계 운영을 받칠 격리 근거·처리 상태·AI 판정 기록 테이블(schema 20 추가)과 큐·packet·판정·계획·실행 도구. 1·2단계 도구와 schema 20 migrator는 구현됐고 운영 DB는 2026-12-01 schema 20으로 변환했다. 증분 회수·정기 sweep·합본은 `codex/stage3-sweep`에 구현됐고 외부 리뷰를 반영했으며 실데이터 적용 전이다. 운영 절차는 [AI 직접 검토 운영](operations/ai-review.md#운영-주기), 변환은 [상태 유지보수](operations/state-maintenance.md#schema-19--20-격리-정리-파이프라인)를 따른다.
- [3단계 정기 sweep과 합본 절차](design/stage3-sweep.md): 1.6.0 버전 정립(정책 묶음), 내용 지도 cache(상태 DB 밖, raw SHA 키), 강화 sweep, `file_pair` 판정·실행, 상보적 누락 합본, watermark·`recall`
- [입고 후 AI 오탐 감사](design/post-intake-ai-audit.md): 방법 확정 → 실제 검토 → 검증된 공통 규칙 반영. 기존 95% 기준을 유지하며, 승인한 사본 교체와 원본을 보존하는 합본 후보 검증은 비공개 실행 기록으로 관리한다. 결정적 사본 선택·복구 후보·본문 signature는 기존 흐름에 통합하며, 의미 검토와 원문 병합 선택은 AI가 수행한다.

## 과거 적용 기록

이미 공개 추적되던 버전별 기록은 [과거 이력 인덱스](history/INDEX.md)에 모았으며 현재 지침을 대신하지 않는다. 대표 변경 근거는 [1.5.4 본문·EPUB 리뷰 보완](history/update_1.5.4.md), [1.5.3 리뷰·병행 포맷](history/update_1.5.3.md), [1.5.2 변환 안전성](history/update_1.5.2.md), [1.5.0 payload 도입](history/update_1.5.0.md)에 남는다. `tools/legacy/`의 고정 ID 감사·dry-run 제한은 [도구 안내](../tools/legacy/README.md)를 따른다.

Git에서 제외된 과거 계획·검토·실기기 문서는 비공개 `.local_docs/history/`에 보존한다. 실제 audit 산출물·DB·backup·manifest·fingerprint는 원래 runtime 경로를 유지한다. 공개 문서는 현재 계약을 설명하고 개인 도서·운영 snapshot을 새로 포함하지 않는다.
