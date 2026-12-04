# file_check 작업 안내

## 문서 진입점

- 현재 사양: [docs/SPEC.md](docs/SPEC.md)
- 미완료 작업과 인수 검증: [docs/TODO.md](docs/TODO.md)
- 개발 설정·검증: [docs/development/setup.md](docs/development/setup.md)
- 코드 소유권·실행기: [docs/development/architecture.md](docs/development/architecture.md)
- “AI가 직접 검토해줘” 요청: [docs/operations/ai-review.md](docs/operations/ai-review.md)의 반복 감사·원문 대조·합본 검증 절차를 따른다. 현재 대화의 실행 승인 범위를 유지하고 검토 결과와 실제 처분을 구별한다.
- 2·3단계 정리(열린 관계·합본·격리 정리) 이어받기: [docs/operations/ai-review-tools.md](docs/operations/ai-review-tools.md)의 CLI 실행서와 기준 수치를 쓴다. 그 문서의 "에이전트 작업 순서"대로 묻지 않고 차례대로 진행한다. 문서화된 절차의 `apply`도 묻지 않고 실행해 보고하며, 묻는 것은 문서에 없는 실행과 예상 밖의 계획뿐이다. 일회성 scratch 스크립트를 새로 만들기 전에 `review_evidence.py`의 하위 명령을 먼저 쓰고, 빠진 기능은 그 모듈에 더한다.

문서 유지보수에는 `project-wiki`를 사용한다. 사양 인덱스와 관련 TODO부터 읽고, 필요한 기능·가이드만 연다. 동작·진입점·운영 절차가 바뀌면 해당 문서와 TODO를 같은 변경에서 갱신한다. 문서 정리는 별도 승인 없는 제품 수정·실제 입고·서비스 재시작·커밋·push를 포함하지 않는다.

## 변경 범위와 검증

- 시작 전에 Git 상태를 확인하고 기존 수정·미추적 파일을 보존한다. README에도 기존 작업이 있을 수 있다.
- 사용자 지시의 도구 효율·모델 역할·위임 규칙을 따른다. 독립 작업의 전체 사용량 절감이나 필요한 독립 검증이 설명될 때만 위임한다. 역할이 없으면 로컬에서 처리한다.
- 관련 소스와 테스트를 근거로 현재 구현·의도한 계약·미검증 결과를 구분한다. 날짜나 완료 표시만으로 실제 인수를 추정하지 않는다.
- 독립 조회는 묶고, 편집·의존 검증은 순서대로 한다. 관련 변경을 모아 가장 작은 유효 검증을 실행하며, 통과 결과는 입력이 그대로면 재사용한다.
- 문구·스타일·문서의 작은 변경은 diff·링크 확인을 기본으로 한다. 동작 버그·데이터·보안·동시성 변경은 실제 입력과 결과를 검증하는 기존 회귀를 사용한다.
- 테스트 환경 문제 때문에 무관한 제품 코드를 바꾸거나 assertion을 약화하지 않는다. 실제 파일·DB·브라우저 확인과 합성 회귀를 따로 보고한다.

## 반드시 지킬 경계

- 라이브러리 실제 변경은 사용자 승인과 관리형 backup·manifest·journal·root lock 경로를 사용한다. Doctor·identity·SHA·대표/판본 보호를 우회하지 않는다. [입고 사양](docs/SPEC/intake.md), [중복 판정](docs/SPEC/duplicate-policy.md) 참고.
- 영구 삭제의 웹 관리와 CLI 보장은 [검토·삭제 운영](docs/operations/review.md#격리와-영구-삭제)을 따른다. 선택 대상과 수량·계획 SHA 확인이 필요한 작업은 backup·manifest를 준비하는 웹 관리 경로를 사용한다.
- `needs_review`를 실패나 자동 삭제 근거로 해석하지 않는다. 파일 형식이 다른 사본·명시적 형제 권·사람 보존 판정은 해당 정책대로 유지한다.
- SQLite와 원본 증거를 용량만 보고 삭제·재작성하지 않는다. 기존 manifest와 fingerprint는 불변 증거다. [상태 계약](docs/SPEC/state-and-index.md), [유지보수](docs/operations/state-maintenance.md) 참고.
- 공식 Python 모듈 경로는 `backend/`의 top-level import다. `backend.*`와 혼용해 process-local lock·receipt·registry를 둘로 만들지 않는다.
- 도서·개인 경로 목록·본문·DB·인증값을 문서나 Git에 넣지 않는다. 기존 ignored 문서를 이동할 때 공개 가능한 계약만 추출하고 ignore 경계를 유지한다.

## 과거 문서와 경로 예외

현재 문서는 SPEC·TODO와 기능·개발·운영·연동 가이드에서 관리한다. 과거 사양을 현재 지침으로 사용하지 않는다. 이미 공개 추적되던 릴리스 기록은 [docs/history/INDEX.md](docs/history/INDEX.md)에서 찾으며, 기록의 과거 미완료 표시는 현행 TODO와 대조한다.

개인 계획·검토·운영 기록은 Git-ignored `.local_docs/history/`에 보존한다. `REAL_DEVICE_TEST_CHECKLIST.md`의 당시 NFD/NFC 실패·무변경 확인·실제 정리 결과도 이 비공개 경로에 유지한다. 현재 실행·인수 절차는 운영 가이드와 TODO를 따른다. `.local_docs/`의 내용은 공개 `docs/history/`로 옮기거나 강제 추적하지 않는다. 문서 이동 전후 `git ls-files`와 `git check-ignore --no-index`로 추적 여부와 적용 ignore 규칙을 따로 확인한다.

기존 내부 참조는 새 경로로 갱신하고, 예전 경로 안내 파일은 확인된 외부·도구 참조가 있을 때만 남긴다. `tools/legacy/README.md`는 도구 옆에서 dry-run·고정 ID·신규 정리 사용 제한을 알려야 하므로 해당 경로에 유지한다.

`.dedup_state/`, 프로젝트 루트 인덱스·로그, 확장에 배포되는 `file_index.json`은 실행기·컨트롤서버 호환 경로여서 이동하지 않는다. 경로 설정의 기준은 `backend/project_paths.py`다.
