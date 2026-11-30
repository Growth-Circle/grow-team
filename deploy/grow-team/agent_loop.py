"""Run the agent reconcile and the activity webhook retries in one process.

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
HEARTBEAT_SECONDS = 600
MAX_CONSECUTIVE_FAILURES = 20
RECONCILE_LIMIT = 100
# Each try takes up to 10 seconds, so five of them fit the budget below. A
# receiver that does not answer must not hold the loop for a hundred tries.
WEBHOOK_LIMIT = 5
RECONCILE_BUDGET_SECONDS = 90
WEBHOOK_BUDGET_SECONDS = 60
LOCK_DIRECTORY = "/data/grow-team-agent-private"


class JobBudgetExceededError(BaseException):
    # Not an Exception: the webhook code catches those around each request and
    # would count the overrun as a failed delivery instead of stopping.
    pass


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}", flush=True)


def on_budget_exceeded(signum: int, frame: Any) -> None:
    raise JobBudgetExceededError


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


# Reconcile comes first: it is what answers the members waiting on an agent.
JOBS: dict[str, tuple[str, float, Callable[[], Any]]] = {
    "reconcile": (
        "reconcile.lock",
        RECONCILE_BUDGET_SECONDS,
        lambda: reconcile_agents(limit=RECONCILE_LIMIT),
    ),
    "activity-webhooks": (
        "activity-webhooks.lock",
        WEBHOOK_BUDGET_SECONDS,
        lambda: send_due_deliveries(limit=WEBHOOK_LIMIT),
    ),
}


def run_iteration(last_logged: dict[str, str]) -> bool:
    """Run every job once, each within its own budget. Returns whether any
    of them failed."""
    failed = False
    for name, (lock_name, budget_seconds, job) in JOBS.items():
        signal.setitimer(signal.ITIMER_REAL, budget_seconds)
        try:
            result = run_locked(lock_name, job)
        except JobBudgetExceededError:
            failed = True
            log(f"{name} passed its budget of {budget_seconds}s; it continues next iteration")
            connections.close_all()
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
            signal.setitimer(signal.ITIMER_REAL, 0)
    return failed


def main() -> None:
    signal.signal(signal.SIGALRM, on_budget_exceeded)
    started = time.monotonic()
    last_logged: dict[str, str] = {}
    last_heartbeat = started
    failures = 0
    log("agent loop started")
    while time.monotonic() - started < MAX_LIFETIME_SECONDS:
        failures = failures + 1 if run_iteration(last_logged) else 0
        if failures >= MAX_CONSECUTIVE_FAILURES:
            log("too many failed iterations; exit so systemd restarts the loop")
            sys.exit(1)
        if time.monotonic() - last_heartbeat >= HEARTBEAT_SECONDS:
            last_heartbeat = time.monotonic()
            log("agent loop alive")
        time.sleep(INTERVAL_SECONDS)
    log("agent loop reached its lifetime; exit so systemd restarts it")


main()
