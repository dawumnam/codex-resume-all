"""Small, synchronous JSON-RPC client for the two local Codex transports."""

import itertools
import json
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

type Message = dict[str, Any]
MAX_FRAME = 32 * 1024 * 1024
TIMEOUT = 45


class CodexError(Exception):
    """A failure the CLI can report without exposing raw server messages."""


def display(value: object, limit: int = 240) -> str:
    """Keep untrusted project names, paths and errors on a single terminal line."""
    return "".join(c if c.isprintable() else " " for c in str(value)[:limit]).strip()


@dataclass(frozen=True)
class Failure:
    message: str


class Rpc:
    def __init__(self, send: Callable[[str], None], receive: Callable[[float], str | bytes]):
        self.send = send
        self.receive = receive
        self.ids = itertools.count(1)

    def _reply(self, method: str, deadline: float) -> Message:
        # A busy daemon can deliver notifications continuously while a request is stuck.
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CodexError(f"Timed out waiting for {method}.")
            try:
                line = self.receive(remaining)
            except TimeoutError as exc:
                raise CodexError(f"Timed out waiting for {method}.") from exc
            if not line:
                raise CodexError(f"Codex closed the connection during {method}.")
            if len(line) > MAX_FRAME:
                raise CodexError(f"Response to {method} exceeded the size limit.")
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError) as exc:
                raise CodexError(f"Invalid JSON from Codex during {method}.") from exc
            if not isinstance(msg, dict):
                raise CodexError(f"Unexpected response to {method}.")
            if "method" in msg:
                # This client never responds to approvals or tool calls.
                continue
            if type(msg.get("id")) is not int or ("error" in msg) == ("result" in msg):
                raise CodexError(f"Malformed response to {method}.")
            return msg

    def batch(
        self, method: str, requests: Iterable[Message]
    ) -> Iterator[tuple[Message, Message | Failure]]:
        pending = {}
        deadline = time.monotonic() + TIMEOUT
        for params in requests:
            number = next(self.ids)
            pending[number] = params
            self.send(json.dumps({"id": number, "method": method, "params": params}))

        while pending:
            msg = self._reply(method, deadline)
            if msg["id"] not in pending:
                raise CodexError(f"Unexpected response ID for {method}.")
            params = pending.pop(msg["id"])
            if "error" in msg:
                error = msg["error"]
                if not isinstance(error, dict) or not isinstance(error.get("message"), str):
                    raise CodexError(f"Malformed error from {method}.")
                yield params, Failure(display(error["message"]))
            elif isinstance(msg["result"], dict):
                yield params, msg["result"]
            else:
                raise CodexError(f"Unexpected result from {method}.")

    def call(self, method: str, params: Message) -> Message:
        _, result = next(self.batch(method, [params]))
        if isinstance(result, Failure):
            raise CodexError(f"Codex {method} failed. {result.message}")
        return result

    def pages(self, method: str, **params: Any) -> Iterator[Any]:
        seen = set()
        while True:
            page = self.call(method, dict(params, limit=100))
            if not isinstance(page.get("data"), list):
                raise CodexError(f"Missing or invalid data from {method}.")
            yield from page["data"]
            cursor = page.get("nextCursor")
            if cursor is None:
                return
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise CodexError(f"Invalid or repeated page cursor from {method}.")
            seen.add(cursor)
            params["cursor"] = cursor
