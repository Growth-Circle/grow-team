"""Run the activity webhook retries and the agent reconcile in one process.

Run through `manage.py shell -c`, so Django starts once. The two systemd
timers that this replaces started Django every 15 seconds.
"""

import fcntl
import json
import os
import signal
import sys
import time
import traceback
from collections.abc import Callable
from typing import Any

from django.db import close_old_connections, connections

from zerver.lib.activity_webhook import send_due_deliveries
from zerver.lib.agent_reconcile import reconcile_agents

INTERVAL_SECONDS = 15
MAX_LIFETIME_SECONDS = 3600
ITERATION_DEADLINE_SECONDS = 90
HEARTBEAT_SECONDS = 600
MAX_CONSECUTIVE_FAILURES = 20
RECONCILE_LIMIT = 100
LOCK_DIRECTORY = "/data/grow-team-agent-private"


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}", flush=True)


def on_deadline(signum: int, frame: Any) -> None:
    log("iteration passed its deadline; exit so systemd restarts the loop")
    sys.exit(1)


def run_locked(lock_name: str, job: Callable[[], Any]) -> Any:
    # Same lock files as the manage.py commands, so a manual run never overlaps.
    fd = os.open(f"{LOCK_DIRECTORY}/{lock_name}", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        close_old_connections()
        return job()
    finally:
        os.close(fd)


JOBS: dict[str, tuple[str, Callable[[], Any]]] = {
    "activity-webhooks": ("activity-webhooks.lock", send_due_deliveries),
    "reconcile": ("reconcile.lock", lambda: reconcile_agents(limit=RECONCILE_LIMIT)),
}


def main() -> None:
    signal.signal(signal.SIGALRM, on_deadline)
    started = time.monotonic()
    last_logged: dict[str, str] = {}
    last_heartbeat = started
    failures = 0
    log("agent loop started")
    while time.monotonic() - started < MAX_LIFETIME_SECONDS:
        failed = False
        for name, (lock_name, job) in JOBS.items():
            signal.alarm(ITERATION_DEADLINE_SECONDS)
            try:
                result = run_locked(lock_name, job)
            except Exception:
                failed = True
                log(f"{name} failed\n{traceback.format_exc()}")
                connections.close_all()
            else:
                text = json.dumps(result, sort_keys=True, default=str)
                if text != last_logged.get(name):
                    last_logged[name] = text
                    log(f"{name} {text}")
            finally:
                signal.alarm(0)
        failures = failures + 1 if failed else 0
        if failures >= MAX_CONSECUTIVE_FAILURES:
            log("too many failed iterations; exit so systemd restarts the loop")
            sys.exit(1)
        if time.monotonic() - last_heartbeat >= HEARTBEAT_SECONDS:
            last_heartbeat = time.monotonic()
            log("agent loop alive")
        time.sleep(INTERVAL_SECONDS)
    log("agent loop reached its lifetime; exit so systemd restarts it")


main()
