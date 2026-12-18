"""Command-line entry point for codex-resume-all."""

import argparse
import fcntl
import itertools
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from websockets.exceptions import ConnectionClosed, WebSocketException

from .server import codex_home, connect, daemon_socket, inventory

BATCH = 6


def resume(client, targets):
    # Each request attaches to the original thread. Never start or replay a turn.
    for batch in itertools.batched(targets, BATCH):
        pending = {
            client.submit("thread/resume", {"threadId": sid, "excludeTurns": True}): sid
            for sid in batch
        }
        while pending:
            msg = client.reply()
            sid = pending.pop(msg["id"])
            if "error" in msg:
                print(f"Skipped {targets[sid]} ({sid}): {msg['error']['message']}", file=sys.stderr)
            elif msg["result"]["thread"]["id"] != sid:
                raise RuntimeError("Codex returned an unexpected chat ID")


def writers():
    # Preflight standalone clients, including stopped processes. Codex enforces the lock.
    directory = (codex_home() / "thread-writer-locks").resolve()
    if not directory.is_dir() or not shutil.which("lslocks"):
        return {}
    result = subprocess.run(
        ["lslocks", "-J", "-u", "-o", "PID,PATH"],
        check=False,
        text=True,
        capture_output=True,
        timeout=5,
    )
    if result.returncode or not result.stdout.strip():
        return {}
    return {
        path.stem: lock["pid"]
        for lock in json.loads(result.stdout)["locks"]
        if lock.get("path")
        and (path := Path(lock["path"])).parent == directory
        and path.suffix == ".lock"
    }


def load(client, chats, dry_run):
    loaded = set(client.pages("thread/loaded/list")) if client else set()
    held = writers() if chats.keys() - loaded else {}
    targets = {}
    failed = 0
    for sid, (label, cwd) in chats.items():
        if sid in loaded:
            if dry_run:
                print(f"Already loaded  {label}")
        elif sid in held:
            print(
                f"Skipped {label} ({sid}), open in another process (PID {held[sid]}).",
                file=sys.stderr,
            )
            failed += 1
        elif not cwd.is_absolute() or not cwd.is_dir() or not os.access(cwd, os.X_OK):
            print(f"Directory unavailable for {label} ({sid}): {cwd}", file=sys.stderr)
            failed += 1
        else:
            targets[sid] = label
            if dry_run:
                print(f"Would load  {label}  {cwd}")
    if dry_run:
        print(
            f"{len(targets)} to load, {len(loaded & chats.keys())} already loaded, "
            f"{failed} unavailable. No chats opened."
        )
        return not failed
    if targets:
        print(f"Loading {len(targets)} chats into Command Center…", flush=True)
        resume(client, targets)
    ready = set(client.pages("thread/loaded/list")) & chats.keys()
    if not ready:
        raise RuntimeError("No chats could be loaded. Check the messages above and retry.")
    print(f"{len(ready)} of {len(chats)} chats ready.", flush=True)
    return len(ready) == len(chats)


def command_center(ws, path):
    # Keep subscriptions alive so even a short idle timeout cannot remove chats during startup.
    with subprocess.Popen(
        ["codex", "agents", "--remote", "unix://" + path, "-c", 'tui.resume_cwd="session"']
    ) as ui:
        while ui.poll() is None:
            try:
                ws.recv(timeout=0.25, decode=False)
            except TimeoutError:
                continue
            except ConnectionClosed:
                break
        return ui.wait()


def run():
    parser = argparse.ArgumentParser(
        prog="codex-resume-all",
        description="Open one native Command Center in this terminal with unarchived local "
        "interactive chats from every account in CODEX_HOME (default ~/.codex). Reuse loaded chats "
        "and keep original IDs and directories. Use the current Codex login.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview without loading chats or opening the interface",
    )
    args = parser.parse_args()
    if not args.dry_run and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("run in an interactive terminal or use --dry-run")

    os.environ["CODEX_HOME"] = str(codex_home())
    with open(__file__, "rb") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another codex-resume-all is loading chats") from None
        login, chats = inventory()
        if not chats:
            print("No unarchived local interactive chats found.")
            return 0
        path = daemon_socket(args.dry_run)
        if path is None:
            return int(not load(None, chats, True))
        with connect(path, login) as (client, ws):
            success = load(client, chats, args.dry_run)
            if args.dry_run:
                return int(not success)
            fcntl.flock(guard, fcntl.LOCK_UN)
            status = command_center(ws, path)
            if not success:
                print(
                    "Some chats were unavailable. Check codex-resume-all --dry-run.",
                    file=sys.stderr,
                )
            return status or int(not success)


def main():
    try:
        return run()
    except KeyboardInterrupt:
        return 130
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.TimeoutExpired,
        WebSocketException,
    ) as exc:
        print(f"codex-resume-all: {exc}", file=sys.stderr)
        return 1
