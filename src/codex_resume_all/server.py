"""Manage local Codex connections without restarting a user's shared server."""

import json
import os
import signal
import stat
import subprocess
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from types import FrameType

from websockets.sync.client import ClientConnection, unix_connect

from .rpc import MAX_FRAME, TIMEOUT, CodexError, Rpc, display


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


@dataclass(frozen=True, repr=False)
class Login:
    provider: str
    user: str | None
    workspace: str | None


def initialize(client: Rpc) -> None:
    result = client.call(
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
    home = result.get("codexHome")
    if (
        not isinstance(home, str)
        or not Path(home).is_absolute()
        or Path(home).resolve() != codex_home()
    ):
        raise CodexError("The app server did not confirm the selected CODEX_HOME.")
    client.send(json.dumps({"method": "initialized", "params": {}}))


def current_login(client: Rpc) -> Login | None:
    info = client.call("account/read", {"refreshToken": False})
    account = info.get("account")
    if account is None:
        return None
    routing = info.get("workspaceRouting")
    if not isinstance(account, dict) or (routing is not None and not isinstance(routing, dict)):
        raise CodexError("Malformed Codex account information.")
    provider = account.get("type")
    user = info.get("userId") or account.get("email")
    workspace = (
        routing.get("chatgptAccountId") if routing is not None else account.get("workspaceName")
    )
    if not isinstance(provider, str) or not provider:
        raise CodexError("Codex returned an unknown login type.")
    if (user is not None or provider == "chatgpt") and not (isinstance(user, str) and user.strip()):
        raise CodexError("Codex did not identify the signed-in user. Check your login.")
    if (routing is not None or workspace is not None) and not (
        isinstance(workspace, str) and workspace.strip()
    ):
        raise CodexError("Codex did not identify the selected workspace.")
    return Login(provider, user, workspace)


def check_login(client: Rpc, expected: Login) -> None:
    if current_login(client) != expected:
        raise CodexError(
            "The Codex server and saved login differ. Finish active work, "
            "then run codex app-server daemon restart and retry."
        )


def stop_child(process: subprocess.Popen[bytes]) -> None:
    """Reap only the child started by this invocation, never the Codex daemon."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _timeout(_number: int, _frame: FrameType | None) -> None:
    raise TimeoutError("Timed out reading local Codex history.")


@contextmanager
def fresh_client(codex: Path) -> Generator[Rpc, None, None]:
    # The saved login can differ from that of an already-running daemon.
    server = subprocess.Popen(
        [codex, "app-server", "--stdio"],
        cwd=Path.home(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    stdin, stdout = server.stdin, server.stdout
    if stdin is None or stdout is None:
        stop_child(server)
        raise CodexError("Cannot open the Codex app-server pipes.")

    def send(line: str) -> None:
        stdin.write((line + "\n").encode())
        stdin.flush()

    def receive(remaining: float) -> bytes:
        signal.setitimer(signal.ITIMER_REAL, remaining)
        try:
            return stdout.readline(MAX_FRAME + 1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    previous = signal.signal(signal.SIGALRM, _timeout)
    try:
        client = Rpc(send, receive)
        initialize(client)
        yield client
    finally:
        signal.signal(signal.SIGALRM, previous)
        with suppress(BrokenPipeError):
            stdin.close()
        try:
            server.wait(timeout=2)
        except subprocess.TimeoutExpired:
            stop_child(server)
        finally:
            stdout.close()


def daemon_socket(codex: Path, dry_run: bool) -> Path | None:
    def daemon(action: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [codex, "app-server", "daemon", action],
            check=False,
            cwd=Path.home(),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT,
        )

    result = daemon("version")
    if result.returncode:
        if dry_run:
            return None
        result = daemon("start")
        if result.returncode:
            detail = display(result.stderr)
            raise CodexError(f"Failed to start the local Codex server. {detail}")
    try:
        info = json.loads(result.stdout)
    except (ValueError, RecursionError) as exc:
        raise CodexError("Invalid daemon status. Check your Codex CLI version.") from exc
    raw = info.get("socketPath") if isinstance(info, dict) else None
    if not isinstance(raw, str) or not Path(raw).is_absolute():
        raise CodexError("Codex did not report an absolute Unix socket path.")
    path = Path(raw)
    details = path.stat()
    if not stat.S_ISSOCK(details.st_mode) or details.st_uid != os.geteuid():
        raise CodexError("Expected a local Codex socket owned by the current OS user.")
    return path


@contextmanager
def connect(path: Path, expected: Login) -> Generator[tuple[Rpc, ClientConnection], None, None]:
    with unix_connect(path, proxy=None, open_timeout=10, close_timeout=2, max_size=MAX_FRAME) as ws:
        try:
            client = Rpc(ws.send, lambda remaining: ws.recv(timeout=remaining))
            initialize(client)
            check_login(client, expected)
            yield client, ws
        finally:
            ws.close()
