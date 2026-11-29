# 미완료 작업

현재 확인할 일과 명시적으로 보류한 작업만 관리한다. 구현·fixture 통과·서버 적용·사용자 실제 인수를 구분한다. 이 목록은 문서 초기화 과정에서 새 제품 작업이나 실데이터 변경을 승인한 것이 아니다.

## 실제 환경 인수

- **일반도서 메타데이터의 운영 인수**: 운영 적용 뒤 [일반도서 원버튼](SPEC/platform-catalog.md#일반도서-메타데이터)의 실제 대상 건수, 판본 후보 선택, 카탈로그의 파일별 표지와 두 번째 실행의 재조회 대상을 확인한다. 정보나루는 인증 설정을 사용하는 환경에서 ISBN과 한국십진분류를 대조한다.
- **Chrome 2.14 실제 인수**: 확장과 대상 탭을 재로드하고 선택 Command+우클릭·일반 확장 메뉴·Command+Shift+L에서 세 platform 결과가 독립 표시되는지 확인한다. 한 platform timeout에도 다른 결과가 보이고 Kakao 웹소설 요청·top-layer 모달/tooltip·일반 우클릭 UX가 정상이어야 한다. [확장 사양](SPEC/chrome-extension.md) 참고.
- **변경 대기열의 운영 UI**: 같은 서버에서 확인형 요청을 연속 등록해 순서·중복 intent·queued 취소·실행 차례 재검증을 확인한다. stale 계획은 mutation 없이 needs_review와 재확인 표시로 남아야 한다. [1.3.9](history/update_1.3.9.md)의 자동 회귀 완료와 별도로 남아 있던 UI 인수이며, 후속 서버 배포만으로 닫지 않는다.
- **실제 work 병합과 alias 입고**: 같은 작품의 두 work 또는 사람 alias에 맞는 정상 신규 파일이 생길 때 현재 preview부터 수행한다. variant/폴더/alias·decision 이력·대표 보존·입고 목적지·최종 Doctor/index를 확인하면 완료다. 과거 1.3.5의 실제 사례 발생 시 검증 결정을 유지하며 운영 서재에 인공 fixture를 남기지 않는다.
- **재개 가능한 신규 디렉터리 입고**: 과거 1.3.7의 남은 소규모 실사용 인수다. 다음 정상 신규 분권 폴더 사례에서 `directory_house_ingest` group의 committed, 자식 operation, unfinished 0, 최종 Doctor와 project/house/선택 extension generation을 확인한다. 후속 `volume_group_merge` 적용 기록은 별개 group이므로 이 인수를 대신하지 않는다.
- **현재 1.5.4 커밋의 CI 증거**: 다음 승인된 공개/릴리스 절차에서 해당 source commit의 CI를 확인한다. 문서 초기화에서 확인한 [최근 접근 가능한 branch CI](https://github.com/twkim96/book_check/actions/runs/33143826980)는 1.5.3 `a165282`의 성공이다. 현재 HEAD `dbcf3aa`는 원격 commit check 조회에서 찾지 못해 확인할 수 없었다. 이는 관측된 CI 실패가 아니며 문서 초기화만을 위해 push나 새 run을 만들지 않는다.


## 보류된 설계와 계측

- **사본 선택 개선의 신규 자료 인수**: [현재 구현](SPEC/duplicate-policy.md#사후-감사사본-선택-개선)은 합성 회귀와 보존된 사례의 읽기 전용 비교로 검증한다. 다음 정상 신규 도서에서 95% 동일성·보관본 선택·AI 복구 검토가 구별되고, 반복된 긴 사본의 잘못된 선택을 피하며 보호·대표·형제 권/형식이 유지되는지 확인한다. 승인된 실제 입고의 journal·Doctor·인덱스와 필요한 [AI 직접 검토](operations/ai-review.md)까지 확인하면 완료다. 기존 사본 교체·합본 입고는 이 신규 자동화 인수를 대신하지 않는다.

- **격리 정리 파이프라인 구현**: [재설계](design/quarantine-review-pipeline.md)의 schema 20 추가 테이블(`quarantine_evidence`·`quarantine_items`·`ai_assessments`·`review_batches`·`recall_watermarks`)과 인덱스, 격리 commit의 근거 기록, `quarantine_review.py`의 assess·plan·apply·recall·sweep. queue·packet, schema 20 migrator, writer 연결, assess·plan·apply는 구현돼 합성 회귀(`public_tests/test_quarantine_review.py`, `test_quarantine_pipeline_migration.py`, `test_quarantine_pipeline_writer.py`, `test_quarantine_cleanup.py`)를 통과했다. migrator·assess·plan은 운영 DB 사본에서 실행했다. 2026-11-29 외부 코드 리뷰(15건)의 근거 방향·stale 근거·진단 근거, plan/apply 연쇄·재검증·관리형 미리보기, trigger·`validate_schema`, migrator writer gate·읽기 전용 계획·backup 보호 지적을 반영하고 회귀를 추가했다. 운영 DB 변환(서버 재시작 전 필요)은 승인 대기다. `user_approved_discard` 폴더 근거 `cleared` 해석은 확정됐다. 남은 것은 recall·sweep과 review_routing 호환이다. sweep은 AI 판정이 없는 `user_approved_discard` 폴더 근거 `cleared` 격리(현재 운영 사본 23건)를 판정 대상에 포함해야 하며, 그 전까지 2단계 `plan`은 이들을 `sweep_deferred`로만 나열한다. [결정 사항](design/quarantine-review-pipeline.md#결정-사항-2026-11-29-확정) 1~6은 확정됐다. 2026-11-30 2차 리뷰(sol 6.2)의 결함 5건(변환 전 구조 검증, epoch별 rollback backup 보존, 교체 재개, 재개 시 승인 상태 보존, `--compute` 자동 정리의 plan 일관성)과 purge 미리보기 SHA 고정을 반영했다. 2026-11-30 3차 리뷰(NO-GO)의 지적도 반영했다: commit 근거의 상태·길이 보존, 교체 의도의 lock 안 기록과 재개 조건, 패치 이후 사람 관계의 전 경로 차단, 사람 폐기의 교착 해소, 재개 항목의 디스크 검증, 변환 계획 단계의 schema 19 구조 검증, gate의 fingerprint trigger 반영, cutoff 필수 확인, 운영 순서 보완. 남은 후속: 비활성 격리본의 기록 `st_dev` drift(관리형 영구 삭제가 거부; 운영 사본 12건)의 처리 경로, 공개 `docs/history/`의 개인 경로·도서명 정리(push 전). 완료 조건은 설계의 인수 기준 통과와 실제 2단계 정리 1회에서 대상 수·바로 정리 수·AI가 읽은 쌍 수·오탐 수를 기록하는 것이다.

- **DB 기반 최근 입고 웹 화면**: 폐기한 물리 `_최근` 링크를 대신해 committed 입고 시각과 file ID를 기준으로 논리적 최근 목록을 제공한다. 이후 시리즈 이동·제목 변경은 현재 활성 경로로 연결하고, 격리·삭제 상태와 부분 실패 run의 실제 입고 여부를 구별한다. 물리 링크를 재생성하지 않는다. 정렬·필터·기간/페이지 이동과 이동 후 조회의 UI 인수까지 확인하면 완료다. [입고 계약](SPEC/intake.md#디렉터리unpack최근-입고) 참고.

- **완료 actual-run 증거의 장기 수명주기**: [1.4.10](history/update_1.4.10.md)의 미참조 backup tier 이후 작업이다. cold object ID·actual-run 참조·복원 조회·hot retention 전환을 함께 설계하고 이력/FK·SHA·crash/restore·성능 계약을 검증해야 완료다. 모든 참조 backup 무기한 누적이나 기존 참조 임의 변경으로 대체하지 않는다. manifest/report 압축과 과거 fingerprint/pair generation archive도 이 참조 계약 전에는 보류한다. [현재 유지보수](operations/state-maintenance.md) 참고.
- **Metadata 전용 retry/backoff/attempt 정책**: 비공개 `.local_docs/history/update_1.4.18_hotfix.md`의 M7에서 이관됐다. 현재 [durable completion queue](SPEC/platform-catalog.md#metadata와-기존-성공값-보존)는 exact pair 재개·실패 보존을 구현했으나 전용 attempt 횟수·retry 시각·backoff 정책 전체를 닫지는 않았다. 재개할 schema/정책 범위와 transient/identity-conflict 처리·중단 재시도 회귀를 먼저 정한다.
- **측정 전 성능 변경**: 후보 graph 조기 cap, Scanner walk/분석 중 writer transaction 분리·bounded batch, strong DSU summary/small-to-large, 같은 batch 대표 FD/hash의 추가 공유, delta Doctor는 실제 병목·읽기/write/lock/RSS 근거가 있을 때만 재개한다. snapshot·inventory·receipt·lazy anchor·sequence eviction 등 이미 구현된 재사용은 이 항목에 다시 포함하지 않는다. 판정 coverage·mandatory pair·mutation SHA·full/final Doctor·복원 성능을 줄여 해결하지 않는다.
- **남은 탐지 recall 검토**: 비공개 `.local_docs/history/dedup_detection_gap_20260712.md`의 앞 anchor 조기 종료 문제는 후속 내부/끝 앵커·포함·ordered-body 보완으로 상당 부분 대체됐다. 단일 회차 조각의 부분 검색과 직접 후보가 빠진 경우까지 모든 옛 사례가 닫혔다는 증거는 없다. 재개 시 현재 코드·보존된 사례로 미탐을 먼저 재현하고 명시 형제 권·사람 distinct/variant 경계를 보존한다. 범위 밖 `different` 전체를 review로 보내거나 자동 삭제하지 않는다.
- **확장 coverage 규칙의 보류 판단**: 비공개 `.local_docs/history/update_1.1.1.md` 계획에 남은 완결 여부의 색 반영과 편수 fallback 실자료 튜닝은 명시 단위·수치 비교 계약과 별도로 남아 있다. 실제 불편 사례와 현재 결과를 대조한 뒤 채택 여부를 정한다. 단위 미상/불일치에 covered를 부여하는 완화는 하지 않는다.
- **PDF 텍스트/OCR·여러 기기 SQLite 동기화**: 과거 명시 보류 범위를 유지한다. 사용자 재개 요청과 손실·동시성·복구 계약이 있을 때 설계한다. PDF 보관·분권 입고 지원이나 EPUB 본문 지원이 이 작업의 완료를 뜻하지 않는다.

## 과거 계획을 읽을 때

공개 `docs/history/`와 비공개 `.local_docs/history/`의 당시 체크박스는 역사적 상태다. 1.2.8/1.2.9의 제목·분권·Sheet 통합 인수는 비공개 이력의 1.3.0~1.2.11 완료 기록으로 확인했으며 현재 작업으로 중복 등록하지 않는다. 1.4.18~1.4.21의 backfill·stored-ID 정합성·wrong-ID 무효화·workflow 통합·서버 적용·Folderling 일반 인수는 후속 1.4.22~1.5.4 적용 기록과 대조했다.

옛 `trust-index`/EPUB 본문/웹 decision/정규화 동일 자동 처리 계획은 검증 snapshot·현재 EPUB·관리 UI·복구 가능한 quarantine으로 대체됐다. legacy P/D 자동 판정·과거 로그의 자동 decision 복원·공개 index 본문 cache는 현재 지원 계약에서 제외한다. Drive 비교·원격 인증/공유·backup wizard 등의 과거 '확장 슬롯'은 확정 작업으로 승격하지 않고 원래 기록에 보존한다.

개별 실자료 review가 남아 있다는 사실만으로 제품 버그를 등록하지 않는다. 새로운 미완료는 현재 증거·다음 동작·완료 조건과 함께 추가하고, 검증되거나 명시 취소된 작업은 필요한 기록을 보존한 뒤 이 목록에서 제거한다.
