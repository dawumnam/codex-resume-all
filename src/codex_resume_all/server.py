"""Local Codex app-server discovery and shared daemon connection."""

import itertools
import json
import os
import signal
import subprocess
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from uuid import UUID

from websockets.sync.client import unix_connect

TIMEOUT = 45


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


class Rpc:
    def __init__(self, send, receive):
        self.send = send
        self.receive = receive
        self.ids = itertools.count(1)

    def submit(self, method, params):
        number = next(self.ids)
        self.send(json.dumps({"id": number, "method": method, "params": params}))
        return number

    def reply(self):
        while True:
            line = self.receive()
            if not line:
                raise RuntimeError("Codex closed its connection unexpectedly")
            msg = json.loads(line)
            if "method" not in msg and "id" in msg:
                return msg

    def call(self, method, params):
        number = self.submit(method, params)
        msg = self.reply()
        if msg["id"] != number:
            raise RuntimeError(f"Unexpected Codex response to {method}")
        if "error" in msg:
            raise RuntimeError(f"Codex {method} failed: {msg['error']['message']}")
        return msg["result"]

    def pages(self, method, **params):
        seen = set()
        while True:
            page = self.call(method, dict(params, limit=100))
            yield from page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return
            if cursor in seen:
                raise RuntimeError(f"Codex repeated a page of {method}")
            seen.add(cursor)
            params["cursor"] = cursor

    def identify(self):
        result = self.call(
            "initialize",
            {
                "clientInfo": {"name": "codex_resume_all", "version": version("codex-resume-all")},
                "capabilities": {
                    "experimentalApi": True,
                    "optOutNotificationMethods": [
                        "item/agentMessage/delta",
                        "item/commandExecution/outputDelta",
                        "item/fileChange/outputDelta",
                        "item/started",
                        "item/completed",
                    ],
                },
            },
        )
        if Path(result["codexHome"]).resolve() != codex_home():
            raise RuntimeError("The app server is using a different CODEX_HOME.")
        self.send(json.dumps({"method": "initialized", "params": {}}))
        info = self.call("account/read", {"refreshToken": False})
        account = info.get("account")
        if not account:
            return None
        routing = info.get("workspaceRouting") or {}
        return (
            account["type"],
            info.get("userId") or account.get("email"),
            routing.get("chatgptAccountId") or account.get("workspaceName"),
        )


def timeout(*_):
    raise TimeoutError("Timed out reading local Codex history")


def list_chats(client):
    chats = {}
    for thread in client.pages(
        "thread/list",
        currentAccountOnly=False,
        archived=False,
        includeAttachedThreads=False,
        sourceKinds=["cli", "vscode"],
        modelProviders=[],
        sortKey="updated_at",
    ):
        if (
            thread.get("source") not in ("cli", "vscode")
            or thread.get("ephemeral")
            or thread.get("attachedToThreadId")
            or thread.get("archived")
        ):
            continue
        sid = str(UUID(thread["id"]))
        title = "".join(c for c in thread.get("name") or "" if c.isprintable())
        chats.setdefault(sid, (title[:80] or sid[:8], Path(thread.get("cwd") or "")))
    return chats


def inventory():
    # A fresh client sees the saved login even if the running daemon predates it.
    server = subprocess.Popen(
        ["codex", "app-server", "--stdio"],
        cwd=Path.home(),
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )

    def send(line):
        server.stdin.write(line + "\n")
        server.stdin.flush()

    previous = signal.signal(signal.SIGALRM, timeout)
    signal.alarm(TIMEOUT)
    try:
        client = Rpc(send, server.stdout.readline)
        login = client.identify()
        if not login:
            raise RuntimeError("Sign in with codex login first.")
        return login, list_chats(client)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        server.stdin.close()
        try:
            server.wait(timeout=2)
        except subprocess.TimeoutExpired:
            server.terminate()
            try:
                server.wait(timeout=2)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
        server.stdout.close()


def daemon_socket(dry_run):
    def daemon(action):
        return subprocess.run(
            ["codex", "app-server", "daemon", action],
            check=False,
            cwd=Path.home(),
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )

    result = daemon("version")
    if result.returncode:
        if dry_run:
            return None
        result = daemon("start")
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Failed to start the local Codex server")
    return json.loads(result.stdout)["socketPath"]


@contextmanager
def connect(path, expected_login):
    # Use the private Unix socket owned by Codex. No network listener or credentials to copy.
    with unix_connect(
        path, proxy=None, open_timeout=10, close_timeout=2, max_size=32 * 1024 * 1024
    ) as ws:
        client = Rpc(ws.send, lambda: ws.recv(timeout=TIMEOUT))
        if client.identify() != expected_login:
            ws.close()
            raise RuntimeError(
                "The Codex server and saved login differ. Finish active work, "
                "then run codex app-server daemon restart and retry."
            )
        yield client, ws
