"""Command-line entry point for codex-resume-all."""

import argparse
import fcntl
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from types import FrameType

from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import ClientConnection

from .history import list_chats, load
from .rpc import CodexError, display
from .server import codex_home, connect, current_login, daemon_socket, fresh_client, stop_child


@contextmanager
def launch_lock(home: Path) -> Generator[int, None, None]:
    # Use the directory inode so separate installs share one lock per profile.
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CodexError("Another codex-resume-all is loading this profile.") from None
        yield fd
    finally:
        os.close(fd)


def command_center(codex: Path, ws: ClientConnection, path: Path) -> int:
    ui = subprocess.Popen(
        [codex, "agents", "--remote", f"unix://{path}", "-c", 'tui.resume_cwd="session"']
    )
    try:
        # Keep subscriptions alive. Only the native UI interacts with user requests.
        while ui.poll() is None:
            try:
                ws.recv(timeout=0.25, decode=False)
            except TimeoutError:
                continue
            except ConnectionClosed:
                break
        return ui.wait()
    finally:
        stop_child(ui)


def run() -> int:
    parser = argparse.ArgumentParser(
        prog="codex-resume-all",
        description="Open unarchived local CLI and editor chats from all accounts in one "
        "native Command Center. Uses the current Codex login and CODEX_HOME (default ~/.codex).",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('codex-resume-all')}"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview chats without resuming them or opening the interface",
    )
    args = parser.parse_args()
    if not args.dry_run and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("run in an interactive terminal or use --dry-run")
    executable = shutil.which("codex")
    if not executable:
        raise CodexError("Install the Codex CLI and ensure codex is on PATH.")
    codex = Path(executable).absolute()

    home = codex_home()
    if not home.is_dir():
        raise CodexError(
            f"Codex home does not exist at {display(home)}. Check CODEX_HOME and run codex login."
        )
    os.environ["CODEX_HOME"] = str(home)
    with launch_lock(home) as lock:
        with fresh_client(codex) as fresh:
            login = current_login(fresh)
            if not login:
                raise CodexError("Sign in with codex login first.")
            if not login.user:
                print(
                    "Codex only reports the login method for this provider. "
                    "Individual credentials cannot be compared.",
                    file=sys.stderr,
                )
            history = list_chats(fresh)
        if not history.chats:
            print("No eligible local interactive chats found.")
            return int(bool(history.invalid))
        path = daemon_socket(codex, args.dry_run)
        if path is None:
            return int(not load(None, history, login, True))

        with connect(path, login) as (client, ws):
            success = load(client, history, login, args.dry_run)
            if args.dry_run:
                return int(not success)
            fcntl.flock(lock, fcntl.LOCK_UN)
            status = command_center(codex, ws, path)
            if not success:
                print(
                    "Some chats were unavailable. Check codex-resume-all --dry-run.",
                    file=sys.stderr,
                )
            return status or int(not success)


def _exit(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


def main() -> int:
    previous = {sig: signal.signal(sig, _exit) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        return run()
    except KeyboardInterrupt:
        return 130
    except (CodexError, OSError, ValueError, subprocess.TimeoutExpired, WebSocketException) as exc:
        print(f"codex-resume-all: {display(exc, 500) or type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
