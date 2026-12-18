import json
import os
import pty
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from uuid import uuid4

from websockets.sync.server import unix_serve


class CommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cwd = self.root
        (self.root / "commands").touch()
        self.home = self.root / "test profile"
        self.home.mkdir()
        self.socket = self.root / "daemon.sock"
        codex = self.root / "codex"
        codex.write_text('#!/bin/sh\nexec "$TEST_PYTHON" "$TEST_CLI" "$@"\n')
        codex.chmod(0o700)
        self.env = {
            "HOME": str(self.root),
            "CODEX_HOME": str(self.home),
            "PATH": str(self.root),
            "TEST_PYTHON": sys.executable,
            "TEST_CLI": str(Path(__file__).with_name("fake_codex.py").resolve()),
        }
        self.chat1 = self.chat("one", "cli")
        self.chat2 = self.chat("two", "vscode")
        self.history = [self.chat1, self.chat2]
        self.loaded = set()
        self.requests = []
        self.user = "current-user"
        self.next_user = None
        self.workspace = "workspace"
        self.reject = None

    def chat(self, name, source="cli", **extra):
        return {"id": str(uuid4()), "name": name, "source": source, "cwd": str(self.root), **extra}

    def handle(self, ws):
        for line in ws:
            request = json.loads(line)
            self.requests.append(request)
            method = request["method"]
            response = {"id": request.get("id")}
            if method == "initialize":
                response["result"] = {"codexHome": str(self.home)}
            elif method == "initialized":
                continue
            elif method == "account/read":
                response["result"] = {
                    "account": {"type": "chatgpt"},
                    "userId": self.user,
                    "workspaceRouting": {"chatgptAccountId": self.workspace},
                }
            elif method == "thread/loaded/list":
                response["result"] = {"data": sorted(self.loaded)}
            elif method == "thread/resume":
                sid = request["params"]["threadId"]
                if sid == self.reject:
                    response["error"] = {"message": "writer busy"}
                else:
                    self.loaded.add(sid)
                    if self.next_user:
                        self.user = self.next_user
                    ws.send(json.dumps({"method": "thread/started", "params": {}}))
                    response["result"] = {"thread": {"id": sid}}
            else:
                raise AssertionError(method)
            ws.send(json.dumps(response))

    def invoke(self, *args):
        (self.root / "history").write_text(json.dumps(self.history))
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with unix_serve(self.handle, path=self.socket) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = subprocess.run(
                    [sys.executable, "-I", "-m", "codex_resume_all", *args],
                    cwd=self.cwd,
                    env=self.env,
                    timeout=12,
                    check=False,
                    stdin=slave,
                    stdout=slave,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.commands = [
            json.loads(line) for line in (self.root / "commands").read_text().splitlines()
        ]
        return result

    def test_one_interface_reuses_loaded_chats_and_resumes_each_missing_id_once(self):
        self.loaded.add(self.chat1["id"])
        self.history.extend(
            [
                self.chat("archived", archived=True),
                self.chat("temporary", ephemeral=True),
                self.chat("attached", attachedToThreadId=self.chat1["id"]),
                self.chat("child", parentThreadId=self.chat2["id"]),
                self.chat("job", "exec"),
            ]
        )
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.loaded, {self.chat1["id"], self.chat2["id"]})
        resumes = [r["params"] for r in self.requests if r["method"] == "thread/resume"]
        self.assertEqual(resumes, [{"threadId": self.chat2["id"], "excludeTurns": True}])
        self.assertNotIn("turn/start", [r["method"] for r in self.requests])
        self.assertEqual(
            [c for c in self.commands if c[0] == "agents"],
            [["agents", "--remote", f"unix://{self.socket}", "-c", 'tui.resume_cwd="session"']],
        )

    def test_preview_with_stopped_server_starts_neither_daemon_nor_ui(self):
        (self.root / "stopped").touch()
        result = self.invoke("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.commands, [["app-server", "--stdio"], ["app-server", "daemon", "version"]]
        )
        self.assertEqual(self.requests, [])

    def test_default_home_reuses_the_existing_daemon_without_reopening_chats(self):
        self.env.pop("CODEX_HOME")
        self.home = self.root / ".codex"
        self.home.mkdir()
        self.loaded.update(chat["id"] for chat in self.history)
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("thread/resume", [r["method"] for r in self.requests])
        self.assertEqual([c[0] for c in self.commands].count("agents"), 1)

    def test_relative_path_uses_the_same_cli_for_discovery_and_ui(self):
        self.cwd = self.home
        self.env["PATH"] = "tools"
        tools = self.cwd / "tools"
        tools.mkdir()
        (self.root / "codex").rename(tools / "codex")
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands[-1][0], "agents")

    def test_no_interactive_chats_leaves_daemon_and_terminal_alone(self):
        self.history = [self.chat("background", "exec")]
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands, [["app-server", "--stdio"]])
        self.assertEqual(self.requests, [])

    def test_stale_daemon_login_stops_before_resume(self):
        self.user = "different-user"
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn("saved login differ", result.stderr)
        self.assertEqual(self.loaded, set())
        self.assertFalse(any(c[0] == "agents" for c in self.commands))

    def test_workspace_change_for_the_same_user_stops_before_resume(self):
        self.workspace = "other"
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.loaded, set())
        self.assertFalse(any(c[0] == "agents" for c in self.commands))

    def test_login_change_while_resuming_prevents_next_batch_and_ui(self):
        self.next_user = "changed-during-restore"
        self.history.extend(self.chat(str(n)) for n in range(12))
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertLess(len(self.loaded), len(self.history))
        self.assertFalse(any(c[0] == "agents" for c in self.commands))

    def test_invalid_row_does_not_hide_healthy_chats(self):
        self.history.insert(0, self.chat("bad id", id="broken"))
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.loaded, {self.chat1["id"], self.chat2["id"]})
        self.assertEqual(self.commands[-1][0], "agents")

    def test_a_writer_conflict_preserves_the_other_chats(self):
        self.reject = self.chat1["id"]
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn("writer busy", result.stderr)
        self.assertEqual(self.loaded, {self.chat2["id"]})
        self.assertEqual(self.commands[-1][0], "agents")

    def test_cold_start_loads_all_batches_but_skips_missing_directories(self):
        (self.root / "stopped").touch()
        self.history.extend(self.chat(str(n)) for n in range(10))
        expected = {chat["id"] for chat in self.history}
        self.history.append(self.chat("missing", cwd=str(self.root / "missing")))
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Directory unavailable", result.stderr)
        self.assertIn(["app-server", "daemon", "start"], self.commands)
        self.assertEqual(self.loaded, expected)
        self.assertEqual(self.commands[-1][0], "agents")
