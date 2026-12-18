"""Select interactive local history and attach by ID, without submitting turns."""

import itertools
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from .rpc import CodexError, Failure, Rpc, display
from .server import Login, check_login, codex_home

BATCH = 6
SOURCES = ("cli", "vscode")


@dataclass(frozen=True)
class Chat:
    label: str
    cwd: Path


@dataclass
class History:
    chats: dict[str, Chat] = field(default_factory=dict)
    invalid: int = 0


def list_chats(client: Rpc) -> History:
    history = History()
    for row in client.pages(
        "thread/list",
        currentAccountOnly=False,
        archived=False,
        includeAttachedThreads=False,
        sourceKinds=list(SOURCES),
        modelProviders=[],
        sortKey="updated_at",
    ):
        if not isinstance(row, dict):
            history.invalid += 1
            continue
        if (
            row.get("source") not in SOURCES
            or row.get("ephemeral")
            or row.get("archived")
            or row.get("attachedToThreadId")
            or row.get("parentThreadId")
        ):
            continue
        try:
            sid = str(UUID(str(row.get("id"))))
        except ValueError:
            history.invalid += 1
            continue
        if sid in history.chats:
            continue
        cwd = row.get("cwd")
        if not isinstance(cwd, str) or "\0" in cwd or not Path(cwd).is_absolute():
            history.invalid += 1
            continue
        title = row.get("name")
        label = display(title, 80) if isinstance(title, str) else ""
        history.chats[sid] = Chat(label or sid[:8], Path(cwd))
    if history.invalid:
        print(f"Skipped {history.invalid} malformed history entries.", file=sys.stderr)
    return history


def writers() -> dict[str, int]:
    # A stale lock file alone doesn't mean a chat is busy. Codex enforces its own
    # locks even where the optional Linux preflight is unavailable.
    directory = (codex_home() / "thread-writer-locks").resolve()
    lslocks = shutil.which("lslocks")
    if not directory.is_dir() or not lslocks:
        return {}
    try:
        result = subprocess.run(
            [Path(lslocks).absolute(), "-J", "-u", "-o", "PID,PATH"],
            check=True,
            capture_output=True,
            timeout=5,
        )
        records = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    locks = records.get("locks") if isinstance(records, dict) else None
    held = {}
    if isinstance(locks, list):
        for lock in locks:
            if not isinstance(lock, dict) or not isinstance(lock.get("path"), str):
                continue
            path = Path(lock["path"])
            pid = lock.get("pid")
            if path.parent == directory and path.suffix == ".lock" and isinstance(pid, int):
                held[path.stem] = pid
    return held


def loaded_ids(client: Rpc) -> set[str]:
    result = set()
    for sid in client.pages("thread/loaded/list"):
        if not isinstance(sid, str) or not sid:
            raise CodexError("Invalid thread ID in the daemon's loaded list.")
        result.add(sid)
    return result


def resume(client: Rpc, targets: dict[str, Chat], login: Login) -> None:
    for batch in itertools.batched(targets, BATCH):
        check_login(client, login)
        requests = ({"threadId": sid, "excludeTurns": True} for sid in batch)
        for params, result in client.batch("thread/resume", requests):
            sid = params["threadId"]
            if isinstance(result, Failure):
                print(f"Skipped {targets[sid].label} ({sid}). {result.message}", file=sys.stderr)
                continue
            thread = result.get("thread")
            if not isinstance(thread, dict) or thread.get("id") != sid:
                raise CodexError("Codex returned an unexpected chat ID.")


def load(client: Rpc | None, history: History, login: Login, dry_run: bool) -> bool:
    chats = history.chats
    loaded = loaded_ids(client) & chats.keys() if client else set()
    held = writers() if chats.keys() - loaded else {}
    targets = {}
    for sid, chat in chats.items():
        label, cwd = chat.label, chat.cwd
        if sid in loaded:
            if dry_run:
                print(f"Already loaded  {label}")
        elif sid in held:
            print(
                f"Skipped {label} ({sid}), open in another process (PID {held[sid]}).",
                file=sys.stderr,
            )
        elif not cwd.is_dir() or not os.access(cwd, os.X_OK):
            print(f"Directory unavailable for {label} ({sid}). {display(cwd)}", file=sys.stderr)
        else:
            targets[sid] = chat
            if dry_run:
                print(f"Would load  {label}  {display(cwd)}")
    if dry_run:
        missing = len(chats) + history.invalid - len(loaded) - len(targets)
        print(
            f"{len(targets)} to load, {len(loaded)} already loaded, "
            f"{missing} unavailable. No chats opened."
        )
        return not missing
    if client is None:
        raise CodexError("The local Codex server is unavailable.")
    if targets:
        print(f"Loading {len(targets)} chats into Command Center…", flush=True)
        resume(client, targets, login)
    ready = loaded_ids(client) & chats.keys()
    check_login(client, login)
    if not ready:
        raise CodexError("No chats could be loaded. Check the messages above and retry.")
    total = len(chats) + history.invalid
    print(f"{len(ready)} of {total} chats ready.", flush=True)
    return len(ready) == total
