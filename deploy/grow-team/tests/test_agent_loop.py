"""Test the agent loop with its Django imports replaced by stubs."""

import contextlib
import sys
import tempfile
import time
import types
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from typing_extensions import override

SCRIPT = Path(__file__).parents[1] / "agent_loop.py"


class AgentLoopTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.webhook_job: Callable[..., Any] = lambda **kwargs: 0
        self.reconcile_job: Callable[..., Any] = lambda **kwargs: {}

        def send_due_deliveries(**kwargs: Any) -> Any:
            self.calls.append(("activity-webhooks", kwargs))
            return self.webhook_job(**kwargs)

        def reconcile_agents(**kwargs: Any) -> Any:
            self.calls.append(("reconcile", kwargs))
            return self.reconcile_job(**kwargs)

        stubs = {
            "django": types.ModuleType("django"),
            "django.db": types.SimpleNamespace(
                close_old_connections=lambda: None,
                connections=types.SimpleNamespace(close_all=lambda: None),
            ),
            "zerver": types.ModuleType("zerver"),
            "zerver.lib": types.ModuleType("zerver.lib"),
            "zerver.lib.activity_webhook": types.SimpleNamespace(
                send_due_deliveries=send_due_deliveries
            ),
            "zerver.lib.agent_reconcile": types.SimpleNamespace(reconcile_agents=reconcile_agents),
        }
        patcher = mock.patch.dict(sys.modules, stubs)
        patcher.start()
        self.addCleanup(patcher.stop)

        source = SCRIPT.read_text()
        # The script starts the loop when it is executed; the tests drive it.
        entry = "\nmain()\n"
        self.assertTrue(source.endswith(entry))
        self.loop: dict[str, Any] = {}
        exec(compile(source.removesuffix(entry), str(SCRIPT), "exec"), self.loop)  # noqa: S102
        self.loop["LOCK_DIRECTORY"] = self.temporary.name

    def set_budgets(self, reconcile: float, webhooks: float) -> None:
        jobs = self.loop["JOBS"]
        for name, budget in (("reconcile", reconcile), ("activity-webhooks", webhooks)):
            lock_name, _, job = jobs[name]
            jobs[name] = (lock_name, budget, job)

    def iterate(self) -> bool:
        self.loop["signal"].signal(self.loop["signal"].SIGALRM, self.loop["on_budget_exceeded"])
        self.addCleanup(
            self.loop["signal"].signal, self.loop["signal"].SIGALRM, self.loop["signal"].SIG_DFL
        )
        failed: bool = self.loop["run_iteration"]({})
        return failed

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def test_reconcile_runs_before_the_webhooks(self) -> None:
        self.assertFalse(self.iterate())

        self.assertEqual(self.names(), ["reconcile", "activity-webhooks"])

    def test_the_webhook_job_makes_at_most_five_tries_per_iteration(self) -> None:
        self.iterate()

        webhook_kwargs = dict(self.calls)["activity-webhooks"]
        self.assertEqual(webhook_kwargs, {"limit": 5})
        self.assertEqual(self.loop["WEBHOOK_LIMIT"], 5)

    def test_a_webhook_job_over_its_budget_does_not_stop_reconcile(self) -> None:
        self.webhook_job = lambda **kwargs: time.sleep(10)
        self.set_budgets(reconcile=5, webhooks=0.2)

        started = time.monotonic()
        failed = self.iterate()
        failed_again = self.iterate()

        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(failed)
        self.assertTrue(failed_again)
        self.assertEqual(self.names(), ["reconcile", "activity-webhooks"] * 2)

    def test_a_reconcile_over_its_budget_does_not_stop_the_webhooks(self) -> None:
        self.reconcile_job = lambda **kwargs: time.sleep(10)
        self.set_budgets(reconcile=0.2, webhooks=5)

        failed = self.iterate()

        self.assertTrue(failed)
        self.assertEqual(self.names(), ["reconcile", "activity-webhooks"])

    def test_the_budget_overrun_is_not_swallowed_by_code_that_catches_exceptions(self) -> None:
        def swallowing_job(**kwargs: Any) -> None:
            with contextlib.suppress(Exception):
                time.sleep(10)

        self.webhook_job = swallowing_job
        self.set_budgets(reconcile=5, webhooks=0.2)

        started = time.monotonic()
        failed = self.iterate()

        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(failed)

    def test_a_failing_job_is_reported_and_the_other_still_runs(self) -> None:
        def failing_job(**kwargs: Any) -> None:
            raise RuntimeError("boom")

        self.reconcile_job = failing_job

        self.assertTrue(self.iterate())
        self.assertEqual(self.names(), ["reconcile", "activity-webhooks"])


if __name__ == "__main__":
    unittest.main()
