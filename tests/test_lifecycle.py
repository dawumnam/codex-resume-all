import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_resume_all.cli import launch_lock
from codex_resume_all.history import writers
from codex_resume_all.rpc import CodexError
from codex_resume_all.server import daemon_socket


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home),
            "PATH": str(self.home),
            "TEST_PYTHON": sys.executable,
        }
        self.command = [sys.executable, "-I", "-m", "codex_resume_all"]

    def test_lock_follows_profile_across_aliases_and_releases_on_failure(self):
        alias = self.home / "alias"
        alias.symlink_to(self.home)
        other = self.home / "other"
        other.mkdir()
        with (
            launch_lock(self.home),
            launch_lock(other),
            self.assertRaisesRegex(CodexError, "loading this profile"),
            launch_lock(alias),
        ):
            self.fail("concurrent loader acquired the same profile")
        with launch_lock(alias) as fd:
            self.assertTrue(os.fstat(fd).st_ino)

    def test_noninteractive_launch_fails_before_codex_is_invoked(self):
        result = subprocess.run(
            self.command,
            cwd=self.home,
            env=self.env,
            input="",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--dry-run", result.stderr)

    def test_missing_executable_has_an_actionable_error(self):
        result = subprocess.run(
            [*self.command, "--dry-run"],
            env=self.env,
            cwd=self.home,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Install the Codex CLI", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_shutdown_reaps_the_discovery_process_without_stopping_a_daemon(self):
        helper = self.home / "codex"
        helper.write_text('#!/bin/sh\nexec "$TEST_PYTHON" "$HOME/blocked.py" "$@"\n')
        helper.chmod(0o700)
        (self.home / "blocked.py").write_text(
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "assert sys.argv[1:] == ['app-server', '--stdio']\n"
            "sys.stdin.readline()\n"
            "Path('pid').write_text(str(os.getpid()))\n"
            "signal.alarm(12)\n"
            "signal.pause()\n"
        )
        proc = subprocess.Popen(
            [*self.command, "--dry-run"],
            cwd=self.home,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            marker = self.home / "pid"
            deadline = time.monotonic() + 5
            while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            proc.terminate()
            _, stderr = proc.communicate(timeout=7)
            self.assertEqual(proc.returncode, 128 + signal.SIGTERM, stderr)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=2)

    def test_invalid_socket_path_is_rejected_before_connect(self):
        ordinary_file = self.home / "regular-file"
        ordinary_file.touch()
        for status in [
            "bad json",
            "{}",
            '{"socketPath":"relative"}',
            json.dumps({"socketPath": str(ordinary_file)}),
        ]:
            result = subprocess.CompletedProcess([], 0, stdout=status)
            with (
                self.subTest(status=status),
                patch("subprocess.run", return_value=result),
                self.assertRaises(CodexError),
            ):
                daemon_socket(self.home / "codex", False)

    def test_preflight_counts_only_writers_in_this_profile(self):
        directory = self.home / "thread-writer-locks"
        directory.mkdir()
        (directory / "stale.lock").touch()
        locks = [
            {"path": str(directory / "active.lock"), "pid": 73},
            {"path": str(self.home / "unrelated.lock"), "pid": 74},
            {"path": None, "pid": 75},
        ]
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps({"locks": locks}))
        with (
            patch.dict(os.environ, self.env),
            patch("shutil.which", return_value="/usr/bin/lslocks"),
            patch("subprocess.run", return_value=result),
        ):
            self.assertEqual(writers(), {"active": 73})

    def test_optional_preflight_timeout_defers_to_native_lock_check(self):
        (self.home / "thread-writer-locks").mkdir()
        with (
            patch.dict(os.environ, self.env),
            patch("shutil.which", return_value="/usr/bin/lslocks"),
            patch("subprocess.run", side_effect=subprocess.TimeoutExpired("lslocks", 5)),
        ):
            self.assertEqual(writers(), {})
