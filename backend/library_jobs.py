"""Persistent, single-worker job records for the local library server."""

from __future__ import annotations

import json
import os
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping


TERMINAL_STATES = frozenset({
    "succeeded", "failed", "needs_review", "interrupted", "cancelled"
})
ACTIVE_STATES = frozenset({"queued", "validating", "running", "verifying"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# Fields that can grow to megabytes per job; the full record stays on /api/jobs/<id>.
_SUMMARY_OMITTED_FIELDS = ("result", "last_event")


def job_summary(record: Mapping[str, object] | None) -> dict | None:
    """Return a list-view copy of a job record without its heavy result fields."""
    if record is None:
        return None
    summary = {
        key: value for key, value in record.items()
        if key not in _SUMMARY_OMITTED_FIELDS
    }
    summary["has_result"] = record.get("result") is not None
    return summary


class JobActiveError(RuntimeError):
    def __init__(self, job_id: str):
        self.job_id = str(job_id)
        super().__init__(f"another job is active: {self.job_id}")


class JobNeedsReview(RuntimeError):
    """The queued intent is safe to keep, but its approved plan is stale."""

    def __init__(self, message: str, *, cause: str | None = None):
        self.cause = cause
        super().__init__(message)


# Diagnostics switch: while this file exists in the runtime directory, each
# job runs under cProfile and leaves profiles/<job_id>.prof and a text top
# list beside it. Off unless someone creates the file; nothing else changes.
PROFILE_SWITCH = "profile_jobs"
PROFILE_TOP = 60


def _run_profiled(root: Path, job_id: str, call: Callable[[], dict], log: Callable[[str], None]) -> dict:
    if not (root / PROFILE_SWITCH).is_file():
        return call()
    import cProfile
    import io
    import pstats
    import time

    profiler = cProfile.Profile()
    started = time.perf_counter()
    profiler.enable()
    try:
        return call()
    finally:
        profiler.disable()
        elapsed = time.perf_counter() - started

        def dump() -> None:
            directory = root / "profiles"
            directory.mkdir(parents=True, exist_ok=True)
            profiler.dump_stats(str(directory / f"{job_id}.prof"))
            text = io.StringIO()
            stats = pstats.Stats(profiler, stream=text)
            text.write(f"job {job_id}: {elapsed:.1f}s wall\n")
            stats.sort_stats("cumulative").print_stats(PROFILE_TOP)
            stats.sort_stats("tottime").print_stats(PROFILE_TOP)
            (directory / f"{job_id}.txt").write_text(text.getvalue(), encoding="utf-8")
            log(f"profile: profiles/{job_id}.prof ({elapsed:.1f}s)")

        _best_effort(dump)


def _best_effort(write, *args) -> None:
    try:
        write(*args)
    except Exception:  # noqa: BLE001 - diagnostics must not block the state write
        pass


class JobStore:
    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()
        self.jobs_dir = self.root / "jobs"
        self.logs_dir = self.root / "logs"
        self.events_dir = self.root / "events"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.events_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # Parsed records keyed by file name and validated by stat: list views
        # poll often and most job files (some several MB) never change again.
        self._parsed: dict[str, tuple[tuple[int, int, int], dict]] = {}

    def _path(self, job_id: str) -> Path:
        if not job_id or any(char not in "0123456789abcdef-" for char in job_id):
            raise ValueError("invalid job id")
        return self.jobs_dir / f"{job_id}.json"

    def _write(self, record: Mapping[str, object]) -> dict:
        value = dict(record)
        path = self._path(str(value["job_id"]))
        temporary = path.with_suffix(".json.tmp")
        # default=str: a result value that is not JSON-native must not make the
        # terminal state write fail (the job would stay "running").
        text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)
        with open(temporary, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        return value

    def create(self, job_type: str, payload: Mapping[str, object]) -> dict:
        with self._lock:
            job_id = str(uuid.uuid4())
            created = _now()
            record = {
                "job_id": job_id,
                "job_type": job_type,
                "state": "queued",
                "stage": "queued",
                "message": "실행 대기 중",
                "created_at": created,
                "updated_at": created,
                "started_at": None,
                "finished_at": None,
                "progress": {"current": 0, "total": 0},
                "payload": dict(payload),
                "result": None,
                "error": None,
                "log_path": str(self.logs_dir / f"{job_id}.log"),
                "event_path": str(self.events_dir / f"{job_id}.jsonl"),
                "last_event": None,
                "actual_run_id": None,
            }
            return self._write(record)

    def get(self, job_id: str) -> dict:
        with self._lock:
            path = self._path(job_id)
            if not path.is_file():
                raise KeyError(job_id)
            try:
                return self._read(path)
            except FileNotFoundError:
                raise KeyError(job_id) from None

    def _read(self, path: Path) -> dict:
        """Shallow copy of the parsed record, reparsed only when the file was
        replaced (inode/size/mtime).  Caller holds the lock; callers must not
        mutate nested values in place."""
        stat = path.stat()
        key = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        cached = self._parsed.get(path.name)
        if cached is None or cached[0] != key:
            cached = (key, json.loads(path.read_text(encoding="utf-8")))
            self._parsed[path.name] = cached
        return dict(cached[1])

    def update(self, job_id: str, **changes) -> dict:
        with self._lock:
            record = self.get(job_id)
            record.update(changes)
            record["updated_at"] = _now()
            return self._write(record)

    def transition_if_state(
        self, job_id: str, expected_states, **changes
    ) -> dict | None:
        """Atomically update a record only while it is in an expected state."""
        with self._lock:
            record = self.get(job_id)
            if record.get("state") not in frozenset(expected_states):
                return None
            record.update(changes)
            record["updated_at"] = _now()
            return self._write(record)

    def append_log(self, job_id: str, message: str) -> None:
        record = self.get(job_id)
        line = f"{_now()} {message.rstrip()}\n"
        with self._lock:
            with Path(record["log_path"]).open("a", encoding="utf-8") as stream:
                stream.write(line)

    def append_event(self, job_id: str, event: Mapping[str, object]) -> None:
        value = {"recorded_at": _now(), **dict(event)}
        line = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) + "\n"
        with self._lock:
            record = self.get(job_id)
            with Path(record["event_path"]).open("a", encoding="utf-8") as stream:
                stream.write(line)
            record["last_event"] = value
            if (
                value.get("phase") == "actual_run_started"
                and value.get("status") == "running"
                and value.get("run_id")
            ):
                record["actual_run_id"] = str(value["run_id"])
            elif (
                value.get("phase") == "preflight_result"
                and value.get("status") == "succeeded"
                and value.get("approved_run_id")
            ):
                record["actual_run_id"] = str(value["approved_run_id"])
            record["updated_at"] = _now()
            self._write(record)

    def events(self, job_id: str, *, limit: int | None = 500) -> list[dict]:
        record = self.get(job_id)
        path = Path(record.get("event_path") or "")
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        wanted = None if limit is None else max(1, min(int(limit), 2000))
        values = []
        # Newest first, stopping at the limit: a long run has thousands of
        # events and the detail view polls for the last few hundred.
        for line in reversed(lines):
            if wanted is not None and len(values) >= wanted:
                break
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                values.append(value)
        values.reverse()
        return values

    def _all_records(self) -> list[dict]:
        """Every record, newest first.  Each is a shallow copy of a parse that
        is reused while the file's inode, size and mtime are unchanged (writes
        replace the file).  Callers must not mutate nested values in place."""
        records = []
        seen = set()
        for path in self.jobs_dir.glob("*.json"):
            try:
                records.append(self._read(path))
            except (OSError, json.JSONDecodeError):
                continue
            seen.add(path.name)
        for name in self._parsed.keys() - seen:
            del self._parsed[name]
        records.sort(key=lambda item: item.get("created_at") or "", reverse=True)
        return records

    def list(self, *, limit: int = 50) -> list[dict]:
        with self._lock:
            records = self._all_records()
            return records[: max(1, min(int(limit), 200))]

    def active_records(self) -> list[dict]:
        """Return every active record; lifecycle decisions must not be paginated."""
        with self._lock:
            return [
                record for record in self._all_records()
                if record.get("state") in ACTIVE_STATES
            ]

    def interrupted_records(self, *, job_type: str | None = None) -> list[dict]:
        """Return all unresolved interrupted jobs so restart recovery is repeatable."""
        with self._lock:
            return [
                record for record in self._all_records()
                if record.get("state") == "interrupted"
                and not record.get("recovery_complete")
                and (job_type is None or record.get("job_type") == job_type)
            ]

    def mark_interrupted_records(self) -> list[dict]:
        interrupted = []
        for record in self.active_records():
            restored = self.update(
                record["job_id"],
                state="interrupted",
                stage="interrupted",
                interrupted_from_state=record.get("state"),
                interrupted_from_stage=record.get("stage"),
                message="서버 재시작으로 작업 상태 확인 필요",
                finished_at=_now(),
                error={
                    "code": "server_restarted",
                    "message": "작업 실행 중 서버가 종료되었습니다. operation 복구 상태를 확인하세요.",
                },
            )
            self.append_event(record["job_id"], {
                "phase": "job_interrupted",
                "status": "interrupted",
                "error_code": "server_restarted",
                "error_message": (
                    "작업 실행 중 서버가 종료되었습니다. operation 복구 상태를 확인하세요."
                ),
            })
            interrupted.append(restored)
        return interrupted

    def mark_interrupted(self) -> int:
        """Keep the established count API for non-server callers and tests."""
        return len(self.mark_interrupted_records())


class JobRunner:
    def __init__(self, store: JobStore):
        self.store = store
        self.handlers: dict[str, Callable] = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="library-job")
        self._start_lock = threading.RLock()
        self._shutting_down = threading.Event()

    def register(self, job_type: str, handler: Callable) -> None:
        if job_type in self.handlers:
            raise ValueError(f"job handler already registered: {job_type}")
        self.handlers[job_type] = handler

    def start(self, job_type: str, payload: Mapping[str, object]) -> dict:
        if job_type not in self.handlers:
            raise KeyError(job_type)
        record = self.store.create(job_type, payload)
        self.executor.submit(self._run, record["job_id"])
        return self.get(record["job_id"])

    def enqueue(self, job_type: str, payload: Mapping[str, object]) -> dict:
        """Queue one mutation behind existing work while preserving serial execution.

        The same active intent is returned instead of being enqueued twice.  The
        handler still has to rebuild and verify its confirmation-bound plan when
        it reaches the front of the queue.
        """
        if job_type not in self.handlers:
            raise KeyError(job_type)
        normalized_payload = dict(payload)
        with self._start_lock:
            for record in self.store.active_records():
                if (
                    record.get("state") in ACTIVE_STATES
                    and record.get("job_type") == job_type
                    and record.get("payload") == normalized_payload
                ):
                    return self.get(str(record["job_id"]))
            return self.start(job_type, normalized_payload)

    def start_exclusive(self, job_type: str, payload: Mapping[str, object]) -> dict:
        """Start a non-queueable service only when no work is active or waiting."""
        with self._start_lock:
            active = self.store.active_records()
            if active:
                raise JobActiveError(str(active[0]["job_id"]))
            return self.start(job_type, payload)

    def _active_in_order(self) -> list[dict]:
        values = self.store.active_records()
        values.sort(key=lambda item: (
            item.get("created_at") or "", item.get("job_id") or ""
        ))
        return values

    def _decorate(
        self,
        record: Mapping[str, object],
        *,
        active_in_order: list[dict] | None = None,
    ) -> dict:
        value = dict(record)
        value["queue_position"] = None
        value["jobs_ahead"] = 0
        if value.get("state") == "queued":
            active = (
                active_in_order
                if active_in_order is not None
                else self._active_in_order()
            )
            for index, item in enumerate(active):
                if item.get("job_id") == value.get("job_id"):
                    value["queue_position"] = index + 1
                    value["jobs_ahead"] = index
                    break
        return value

    def cancel(self, job_id: str) -> dict:
        """Cancel a job only while it is still waiting in the local queue."""
        with self._start_lock:
            record = self.store.transition_if_state(
                job_id,
                {"queued"},
                state="cancelled",
                stage="cancelled",
                message="대기 작업 취소됨",
                finished_at=_now(),
                error=None,
            )
            if record is None:
                current = self.store.get(job_id)
                raise RuntimeError(
                    "실행을 시작한 작업은 취소할 수 없습니다: "
                    f"state={current.get('state')}"
                )
            self.store.append_log(job_id, "queued job cancelled")
            self.store.append_event(job_id, {
                "phase": "job_cancelled",
                "status": "cancelled",
            })
            return self._decorate(self.store.get(job_id))

    def _run(self, job_id: str) -> None:
        if self._shutting_down.is_set():
            # Stopping server: a queued job stays queued (the next start marks
            # it interrupted) instead of running after the HTTP server, WAL
            # monitor and read keeper are gone.
            return
        record = self.store.get(job_id)
        handler = self.handlers[record["job_type"]]

        def progress(
            current: int,
            total: int,
            message: str,
            *,
            stage: str = "running",
            event: Mapping[str, object] | None = None,
        ) -> None:
            self.store.update(
                job_id,
                state="running",
                stage=stage,
                message=message,
                progress={"current": int(current), "total": int(total)},
            )
            self.store.append_log(job_id, message)
            if event is not None:
                self.store.append_event(job_id, event)

        progress.log = lambda message: self.store.append_log(job_id, str(message))

        started = _now()
        claimed = self.store.transition_if_state(
            job_id,
            {"queued"},
            state="validating",
            stage="validating",
            message="실행 전 상태 확인 중",
            started_at=started,
        )
        if claimed is None:
            return
        try:
            _best_effort(self.store.append_log, job_id, "job started")
            result = _run_profiled(
                self.store.root, job_id,
                lambda: handler(record["payload"], progress),
                lambda message: _best_effort(self.store.append_log, job_id, message),
            )
            terminal_state = str(result.pop("_job_state", "succeeded"))
            terminal_message = str(result.pop("_job_message", "작업 완료"))
            if terminal_state not in {"succeeded", "needs_review"}:
                raise RuntimeError(f"invalid job terminal state: {terminal_state}")
            self.store.update(
                job_id,
                state=terminal_state,
                stage=terminal_state,
                message=terminal_message,
                finished_at=_now(),
                result=result,
                error=None,
            )
            # The terminal state is already recorded: a log failure must not
            # turn a finished job into a failed one.
            _best_effort(self.store.append_log, job_id, f"job {terminal_state}")
        except JobNeedsReview as exc:
            _best_effort(self.store.append_log, job_id, f"job needs review: {exc}")
            _best_effort(self.store.append_event, job_id, {
                "phase": "job_needs_review",
                "status": "needs_review",
                "error_code": "reconfirmation_required",
                "error_message": str(exc),
                "cause": exc.cause,
            })
            self.store.update(
                job_id,
                state="needs_review",
                stage="needs_review",
                message="대기 중 상태가 변경되어 재확인 필요",
                finished_at=_now(),
                error={
                    "code": "reconfirmation_required",
                    "message": str(exc),
                },
            )
        except Exception as exc:  # noqa: BLE001 - persisted boundary
            # Log/event writes are best effort here: the terminal state below
            # must be recorded even when the log itself cannot be written.
            _best_effort(self.store.append_log, job_id, traceback.format_exc())
            _best_effort(self.store.append_event, job_id, {
                "phase": "job_failed",
                "status": "failed",
                "error_code": type(exc).__name__,
                "error_message": str(exc),
            })
            self.store.update(
                job_id,
                state="failed",
                stage="failed",
                message="작업 실패",
                finished_at=_now(),
                error={"code": type(exc).__name__, "message": str(exc)},
            )

    def get(self, job_id: str) -> dict:
        return self._decorate(self.store.get(job_id))

    def list(self, *, limit: int = 50) -> list[dict]:
        records = self.store.list(limit=limit)
        active = self._active_in_order() if any(
            record.get("state") == "queued" for record in records
        ) else []
        return [
            self._decorate(record, active_in_order=active) for record in records
        ]

    def shutdown(self, *, wait: bool = False) -> None:
        """Stop starting jobs; with ``wait`` let only the running one finish."""
        self._shutting_down.set()
        self.executor.shutdown(wait=wait, cancel_futures=True)
