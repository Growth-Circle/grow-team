"""Test how the agent loop is started and what systemd does when it fails."""

import configparser
import os
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from typing_extensions import override

DEPLOY = Path(__file__).parents[1]


class AgentLoopScriptTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.calls = self.root / "calls"
        deploy = self.root / "deploy"
        deploy.mkdir()
        script = deploy / "agent-loop.sh"
        script.write_text((DEPLOY / "agent-loop.sh").read_text())
        script.chmod(0o700)
        (deploy / "agent_loop.py").write_text("print('loop')\n")
        compose = deploy / "compose.sh"
        compose.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{self.calls}'\n")
        compose.chmod(0o700)
        self.script = script
        # A short path: the limit for a Unix socket path is about 100 bytes.
        socket_directory = tempfile.TemporaryDirectory(prefix="al")
        self.addCleanup(socket_directory.cleanup)
        self.socket_path = Path(socket_directory.name) / "docker.sock"

    def start(self) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [str(self.script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={
                **os.environ,
                "DOCKER_SOCKET": str(self.socket_path),
                "DOCKER_SOCKET_POLL_SECONDS": "0.1",
            },
        )
        self.addCleanup(process.kill)
        return process

    def test_it_waits_for_a_missing_socket_and_starts_once_it_exists(self) -> None:
        process = self.start()

        time.sleep(0.5)
        self.assertIsNone(process.poll())
        self.assertFalse(self.calls.exists())

        with socket.socket(socket.AF_UNIX) as docker_socket:
            docker_socket.bind(str(self.socket_path))
            _, stderr = process.communicate(timeout=10)

        self.assertEqual(process.returncode, 0, stderr)
        self.assertIn("waiting for the Docker socket", stderr)
        self.assertIn("grow_team_agent_loop", self.calls.read_text())

    def test_it_starts_at_once_when_the_socket_exists(self) -> None:
        with socket.socket(socket.AF_UNIX) as docker_socket:
            docker_socket.bind(str(self.socket_path))
            process = self.start()
            _, stderr = process.communicate(timeout=10)

        self.assertEqual(process.returncode, 0, stderr)
        self.assertNotIn("waiting", stderr)
        self.assertIn("grow_team_agent_loop", self.calls.read_text())


def read_unit(name: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # unit keys are case-sensitive
    parser.read(DEPLOY / "systemd" / name)
    return parser


class AgentLoopUnitTest(unittest.TestCase):
    def test_a_missing_socket_does_not_skip_the_start(self) -> None:
        unit = read_unit("grow-team-agent-loop.service")["Unit"]

        self.assertNotIn("ConditionPathExists", unit)
        self.assertNotIn("Requisite", unit)

    def test_a_failed_unit_starts_the_alert_for_that_unit(self) -> None:
        unit = read_unit("grow-team-agent-loop.service")
        alert = unit["Unit"]["OnFailure"]

        self.assertEqual(alert, "grow-team-failure-alert@%n.service")
        template = alert.replace("@%n", "@")
        self.assertTrue((DEPLOY / "systemd" / template).exists())

    def test_a_loop_that_dies_at_once_ends_up_failed_but_one_restart_an_hour_does_not(self) -> None:
        unit = read_unit("grow-team-agent-loop.service")
        interval = int(unit["Unit"]["StartLimitIntervalSec"])
        burst = int(unit["Unit"]["StartLimitBurst"])
        restart = int(unit["Service"]["RestartSec"])

        self.assertLess(burst * restart, interval)
        self.assertLess(interval, 3600)

    def test_stopping_a_loop_that_outlived_its_client_cannot_fail_the_unit(self) -> None:
        service = read_unit("grow-team-agent-loop.service")["Service"]

        self.assertTrue(service["ExecStartPre"].startswith("-"))
        self.assertTrue(service["ExecStopPost"].startswith("-"))


if __name__ == "__main__":
    unittest.main()
