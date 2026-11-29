"""Preserve committed SQLite data when the server loses its WAL pathname."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import time

import decision_store
from mutation_io import (MutationLockBusy, ensure_directory_nofollow,
                         inspect_regular_file, mutation_lock_for_roots)


logger = logging.getLogger(__name__)


def recovery_directory(state_db: Path) -> Path:
    return state_db.parent / "wal-recovery"


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISREG(info.st_mode) else None


class WalRecovery:
    def __init__(self, state_db: Path, keeper, store, house_dir: Path, temp_dir: Path):
        self.state_db = state_db
        self.wal = state_db.with_name(state_db.name + "-wal")
        self.keeper = keeper
        self.store = store
        self.house_dir = house_dir
        self.temp_dir = temp_dir
        self.main_identity = _file_identity(state_db) if keeper is not None else None
        self.wal_identity = _file_identity(self.wal) if keeper is not None else None
        self.lock = threading.Lock()
        self.incident = None

    def status(self) -> dict | None:
        if self.wal_identity is None:
            return None
        with self.lock:
            if self.incident is None:
                if _file_identity(self.state_db) != self.main_identity:
                    self.incident = {"code": "database_path_changed", "backup": "unavailable"}
                elif _file_identity(self.wal) != self.wal_identity:
                    self.incident = {"code": "wal_disconnected", "backup": "pending"}
                if self.incident:
                    logger.error("SQLite storage incident: %s", self.incident["code"])
            return dict(self.incident) if self.incident else None

    def save_if_idle(self) -> None:
        incident = self.status()
        if not incident or incident["backup"] != "pending" or self.store.active_records():
            return
        try:
            with mutation_lock_for_roots(self.house_dir, self.temp_dir, "library-wal-rescue"):
                with self.lock:
                    if self.incident["backup"] != "pending" or self.store.active_records():
                        return
                    self.incident["backup"] = "saving"
                self._save()
        except MutationLockBusy:
            return
        except Exception:
            with self.lock:
                self.incident["backup"] = "failed"
            logger.exception("Could not save the SQLite WAL recovery snapshot")

    def _save(self) -> None:
        if _file_identity(self.state_db) != self.main_identity:
            raise RuntimeError("Database path changed before WAL recovery backup")
        parent = recovery_directory(self.state_db)
        ensure_directory_nofollow(parent, mode=0o700)
        directory = Path(tempfile.mkdtemp(prefix=f"{self.state_db.name}.", dir=parent))
        snapshot = directory / "state.sqlite3"
        snapshot.touch(mode=0o600, exist_ok=False)
        deadline = time.monotonic() + 60

        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise RuntimeError("WAL recovery backup exceeded its time budget")

        with closing(sqlite3.connect(snapshot)) as copy:
            # A new connection to the source path would miss the detached WAL.
            self.keeper.backup(copy, pages=256, progress=progress, sleep=0.1)
            if copy.execute("PRAGMA journal_mode = DELETE").fetchone()[0] != "delete":
                raise RuntimeError("WAL recovery snapshot is not self-contained")
        with closing(decision_store.connect_state_db_readonly(snapshot)) as copy:
            decision_store.validate_schema(copy)
            unfinished = decision_store.doctor_issues(copy, verify_files=False, check_integrity=False)
        evidence = inspect_regular_file(snapshot)
        with snapshot.open("rb") as handle:
            os.fsync(handle.fileno())
        receipt = directory / "recovery.json"
        with receipt.open("x", encoding="utf-8") as handle:
            json.dump({
                "created_at": datetime.now(timezone.utc).isoformat(),
                "state_db": str(self.state_db), "main_identity": self.main_identity,
                "snapshot": snapshot.name, "sha256": evidence.sha256,
                "doctor_issue_count": len(unfinished),
            }, handle)
            handle.flush()
            os.fsync(handle.fileno())
        for path in (directory, parent):
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        with self.lock:
            self.incident = {**self.incident, "backup": "ready", "recovery_id": directory.name,
                             "doctor_issue_count": len(unfinished)}
        logger.warning("Saved SQLite WAL recovery snapshot: %s", receipt)
