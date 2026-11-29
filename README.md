# file_check

개인 TXT·EPUB·PDF 라이브러리를 스캔하고, 제목·권/회차·본문 근거로 중복과 판본을 구분하는 도구입니다. Folderling은 신규 도서 입고와 시리즈 정리를 수행하고, 도서 관리 웹 화면과 Chrome 확장은 검토·검색을 돕습니다.

Folderling과 웹 관리의 실제 파일 변경은 백업·일회성 승인·manifest·operation journal을 사용합니다. 자동 중복 정리는 복구 가능한 격리이며, 영구 삭제는 [웹 관리와 CLI의 실행 범위·보장](docs/operations/review.md#격리와-영구-삭제)을 구분합니다. [자동 판정 기준](docs/SPEC/duplicate-policy.md)과 [운영·복구 절차](docs/operations/folderling.md)를 확인하세요.

## 빠른 시작

저장소 루트에서 실행합니다. 개발 기준과 경로 설정은 [개발 안내](docs/development/setup.md)에 있습니다.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

새 설치에서 상태 DB가 없을 때만 빈 DB를 초기화합니다. 기존 DB가 있으면 [schema 변환 안내](docs/operations/state-maintenance.md)를 먼저 확인합니다.

```bash
PYTHONPATH=backend .venv/bin/python backend/dedup_decisions.py init --run
.venv/bin/python scanner.py
.venv/bin/python deduplicator.py --dry-run --rescan
```

Scanner는 인덱스와 DB 분석을 갱신합니다. 중복 검사 `--dry-run`도 cache·보고서 등을 기록할 수 있습니다. 이들까지 변경하지 않는 계획은 `deduplicator.py --pure-plan`입니다.

웹 화면을 빌드하고 서버를 시작합니다.

```bash
npm --prefix library_frontend ci
npm --prefix library_frontend run build
.venv/bin/python run_library_server.py
```

기본 주소는 `http://127.0.0.1:9012`입니다. 실제 입고 전에는 [Folderling 실행 안내](docs/operations/folderling.md)를 읽습니다. Chrome 설치·인덱스 업로드는 [확장 안내](docs/SPEC/chrome-extension.md)에 있습니다.

## 문서

- [현재 사양과 기능별 안내](docs/SPEC.md)
- [미완료 작업과 남은 인수 검증](docs/TODO.md)
- [개발·검증 명령](docs/development/setup.md), [코드 구조](docs/development/architecture.md)
- [검토·복원·영구 삭제](docs/operations/review.md), [상태 저장·백업·schema 변환](docs/operations/state-maintenance.md)
- [플랫폼 연동](docs/integrations/platforms.md), [Google Sheet](docs/integrations/google-sheet.md), [로컬 관리 API](docs/integrations/library-api.md)

이미 공개 추적되던 버전별 기록은 [과거 이력](docs/history/INDEX.md)에 모았습니다. 현재 동작과 남은 작업은 SPEC·TODO에서 관리합니다. 개인 운영 기록은 Git에서 제외되는 `.local_docs/history/`에 보존하며, DB·도서·인증 정보와 실제 audit 산출물을 공개 문서로 옮기지 않습니다.
