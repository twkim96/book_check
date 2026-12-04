# 개발 환경과 검증

## 기준 환경

CI는 Python 3.12, Node 22를 사용하며 Python은 Ubuntu/macOS에서 검증한다. 의존성 범위는 `requirements*.txt`, `library_frontend/package.json`과 lockfile이 기준이다. 이 저장소는 `.venv`를 사용한다. 운영 `.venv`는 Homebrew Python 3.14로 만든다(2026-12-04에 Command Line Tools 3.9에서 전환, 전체 회귀 같은 결과, auditor·index 로드 10~20% 빠름). 서버(PM2)와 control server 설정은 경로 `.venv/bin/python`만 가리키므로 내용만 바꾸면 된다. 이전 환경은 `.venv39`에 남겨 두었고, 되돌릴 때는 서버를 멈추고 두 폴더 이름을 바꾼 뒤 재시작한다. SQLite 빌드에 따라 마지막 writer가 닫을 때 `-wal`·`-shm`을 남기는지가 다르다(macOS 기본은 남김, Homebrew는 지움). 읽기 전용 연결은 지워진 `-wal`을 빈 파일로 다시 만든다. 루트에 있는 호환 실행기 또는 `PYTHONPATH=backend` top-level import 경로로 실행한다. `dedup_decisions.py`, `dedup_recover.py`, `restore_suspects.py`, `run_house_cleanup_once.py`는 루트 실행기가 없으므로 `backend/`의 실제 경로를 사용한다.

```bash
/opt/homebrew/bin/python3.14 -m venv .venv   # PATH의 python3가 pyenv·anaconda일 수 있어 경로로 지정
.venv/bin/python -m pip install -r requirements-dev.txt
npm --prefix library_frontend ci
```

새 DB가 필요한 로컬 개발은 운영 roots 대신 빈 별도 디렉터리와 state 경로를 지정한다. 환경 변수는 `backend/project_paths.py`가 import될 때 읽는다.

| 변수 | 기본값·역할 |
| --- | --- |
| `FILE_CHECK_PROJECT_ROOT` | 저장소 루트; 생성 index와 호환 runtime 위치 |
| `FILE_CHECK_HOUSE_DIR` | `~/Documents/txt_house`; 보유 라이브러리 |
| `FILE_CHECK_TEMP_DIR` | `~/Documents/txt_temp`; 입고·검토 입력 |
| `FILE_CHECK_STATE_DIR` | `<project>/.dedup_state`; DB와 관리 증거 |

기존 운영 DB를 새 빈 DB로 덮어쓰거나 구 schema를 초기화로 우회하지 않는다. 초기 생성은 README, 기존 DB 변환은 [상태 유지보수](../operations/state-maintenance.md)를 따른다.

## 실행·빌드

[README 빠른 시작](../../README.md#빠른-시작)의 Scanner·dry-run·웹 시작 명령을 사용한다. 실행기 옵션은 `--help`에서 확인한다. 프런트 개발은 다음과 같다.

```bash
npm --prefix library_frontend run dev
```

Vite는 5174에서 `/api`와 `/health`를 127.0.0.1:9012로 proxy한다. 웹 서버 기본은 Waitress이고 `--server flask`로 개발 서버를 선택할 수 있다. host·port·DB·house·temp·index·runtime·frontend-dist는 `run_library_server.py --help`의 옵션을 따른다. 운영 서버는 hot reload하지 않으며 [설치·재시작 확인](../operations/folderling.md#서버-적용-확인)을 따른다.

## 검증

공개 회귀는 임시 디렉터리의 합성 파일만 사용한다. 개인 운영 fixture `tests/`는 Git에서 제외돼 있으므로 clone/CI의 필수 기준으로 사용하지 않는다.

```bash
.venv/bin/python -m pytest -q public_tests
.venv/bin/python -m pyflakes backend tools *.py
.venv/bin/python -m coverage run --source=backend -m pytest -q public_tests
.venv/bin/python -m coverage report --fail-under=70
npm --prefix library_frontend run test:progress
npm --prefix library_frontend run build
node --check extension/content.js
node --check extension/background.js
node --experimental-default-type=module extension/check_context_search.mjs
.venv/bin/python extension/check_normalizer_parity.py
git diff --check
```

`.github/workflows/ci.yml`이 required CI 구성의 기준이다. typecheck와 build의 중복 실행 여부는 작업 범위·CI gate에 맞춘다. 동작 변경은 각 사양의 관련 파일부터 검증하고 구체적인 통합 위험이 있을 때만 확장한다. 문서만 변경하면 diff·파일/anchor 링크·명령 경로 확인을 기본으로 하며 full product suite를 자동 재실행하지 않는다.

자동 회귀·build·배포는 설치된 Chrome이나 라이브 파일·실제 네트워크 인수를 대신하지 않는다. [TODO](../TODO.md)에 pending acceptance와 접근할 수 없는 CI 증거를 유지한다.
