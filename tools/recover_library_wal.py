"""Recover a detached WAL through the managed book_check stop/start sequence."""
from __future__ import annotations

import argparse
from contextlib import closing
import http.cookiejar
from itertools import zip_longest
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen

import decision_store
from library_wal_recovery import recovery_directory
from mutation_io import inspect_regular_file, mutation_lock_for_roots
from project_paths import HOUSE_DIR, PROJECT_ROOT, STATE_DB, TEMP_DIR


CONTROL_URL = "http://127.0.0.1:9000"
LIBRARY_URL = "http://127.0.0.1:9012"
SERVICE = "/api/services/book_check"


def library_json(path):
    try:
        stream = urlopen(LIBRARY_URL + path, timeout=8)
    except HTTPError as exc:
        if path != "/health" or exc.code != 503:
            raise
        stream = exc
    with stream:
        return json.load(stream)


class ControlServer:
    def __init__(self):
        password = os.environ.get("CONTROL_PASSWORD")
        if not password:
            env = Path.home() / ".control-server/config/run.env"
            for line in env.read_text(encoding="utf-8").splitlines():
                if line.startswith("CONTROL_PASSWORD="):
                    values = shlex.split(line.partition("=")[2], comments=True)
                    if len(values) == 1:
                        password = values[0]
                    break
        if not password:
            raise RuntimeError("Control Server login credential is unavailable")
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf = None
        self.csrf = self.request("/api/auth/login", {"password": password})["csrf_token"]

    def request(self, path, payload=None):
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers.update({"Content-Type": "application/json", "Origin": CONTROL_URL})
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        data = json.dumps(payload).encode() if payload is not None else None
        with self.opener.open(Request(CONTROL_URL + path, data=data, headers=headers), timeout=30) as response:
            return json.load(response)

    def status(self):
        service = self.request(SERVICE)
        if service.get("port") != 9012 or Path(service["cwd"]).resolve() != PROJECT_ROOT:
            raise RuntimeError("Control Server book_check does not match this checkout")
        return service["runtime"]

    def action(self, action):
        if self.request(f"{SERVICE}/actions/{action}", {}).get("ok") is not True:
            raise RuntimeError(f"Control Server {action} did not succeed")


def verified_receipt(health):
    incident = health.get("recovery", {})
    name = incident.get("recovery_id")
    if (health.get("state_db") != str(STATE_DB) or incident.get("code") != "wal_disconnected"
            or incident.get("backup") != "ready" or incident.get("doctor_issue_count") != 0
            or not isinstance(name, str) or not name.startswith(STATE_DB.name + ".")
            or Path(name).name != name):
        raise RuntimeError("A verified, idle WAL recovery snapshot is required before stopping the server")
    directory = recovery_directory(STATE_DB) / name
    receipt = json.loads((directory / "recovery.json").read_text(encoding="utf-8"))
    current = STATE_DB.stat()
    snapshot = directory / "state.sqlite3"
    if (receipt["state_db"] != str(STATE_DB) or receipt["snapshot"] != snapshot.name
            or receipt["main_identity"] != [current.st_dev, current.st_ino]
            or receipt["doctor_issue_count"] != 0
            or inspect_regular_file(snapshot).sha256 != receipt["sha256"]):
        raise RuntimeError("WAL recovery snapshot or database identity changed")
    return snapshot


def verify_checkpoint(current: Path, snapshot: Path) -> None:
    """Require the checkpointed database to contain the rescued committed rows."""
    with closing(decision_store.connect_state_db(current)) as live, closing(
        decision_store.connect_state_db_readonly(snapshot)
    ) as rescued:
        issues = decision_store.doctor_issues(live)
        if issues:
            raise RuntimeError(f"Doctor rejected the checkpoint: {issues[0]['kind']}")
        schema = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
        if list(map(tuple, live.execute(schema))) != list(map(tuple, rescued.execute(schema))):
            raise RuntimeError("Checkpoint schema differs from recovery snapshot")
        for name, sql in live.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"):
            escaped = name.replace('"', '""')
            query = f'SELECT * FROM "{escaped}"'
            if "WITHOUT ROWID" not in sql.upper():
                query += " ORDER BY rowid"
            for current_row, rescued_row in zip_longest(live.execute(query), rescued.execute(query)):
                if current_row != rescued_row:
                    raise RuntimeError(f"Checkpoint differs from the recovery snapshot in {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Stop, check the recovered DB, and start book_check")
    args = parser.parse_args()
    try:
        snapshot = verified_receipt(library_json("/health"))
        if not args.apply:
            print(f"Verified WAL recovery snapshot: {snapshot}")
            return 0
        controller = ControlServer()
        with mutation_lock_for_roots(HOUSE_DIR, TEMP_DIR, "recover-library-wal"):
            if verified_receipt(library_json("/health")) != snapshot:
                raise RuntimeError("WAL recovery snapshot changed")
            if any(job["state"] in {"queued", "running"} for job in library_json("/api/jobs")["data"]):
                raise RuntimeError("Library jobs are still active")
            runtime = controller.status()
            if runtime["state"] != "unhealthy" or not runtime.get("pid") or runtime.get("unmanaged"):
                raise RuntimeError("Control Server must own the unhealthy library process")
            controller.action("stop")
            if controller.status()["state"] != "stopped":
                raise RuntimeError("Library process has not stopped")
            files = [str(path) for path in (STATE_DB, *(Path(str(STATE_DB) + s) for s in ("-wal", "-shm"))) if path.exists()]
            holders = subprocess.run(["lsof", "-t", *files], capture_output=True, text=True)
            if holders.returncode != 1 or holders.stdout.strip() or holders.stderr.strip():
                raise RuntimeError("Could not confirm that all DB handles are closed")
            try:
                verify_checkpoint(STATE_DB, snapshot)
            except (RuntimeError, OSError, sqlite3.Error) as exc:
                raise RuntimeError(f"Library remains stopped. Recovery snapshot: {snapshot}. {exc}") from exc
            controller.action("start")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if library_json("/health").get("ok") and controller.status()["state"] == "running":
                    print(f"Library DB recovered and verified. Recovery snapshot: {snapshot}")
                    return 0
            except (URLError, TimeoutError):
                pass
            time.sleep(1)
        raise RuntimeError("Library did not pass health after the managed restart")
    except (RuntimeError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
