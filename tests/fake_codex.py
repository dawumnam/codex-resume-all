"""Local CLI double for tests. No access to a real Codex profile is needed."""

import json
import os
import sys
from pathlib import Path


def serve(home, history):
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if method == "initialize":
            result = {"codexHome": str(home)}
        elif method == "initialized":
            continue
        elif method == "account/read":
            result = {
                "account": {"type": "chatgpt"},
                "userId": "current-user",
                "workspaceRouting": {"chatgptAccountId": "workspace"},
            }
        elif method == "thread/list":
            params = request["params"]
            assert params["currentAccountOnly"] is False
            assert params["archived"] is False
            assert params["includeAttachedThreads"] is False
            assert set(params["sourceKinds"]) == {"cli", "vscode"}
            if "cursor" in params:
                assert params["cursor"] == "second-page"
                result = {"data": history[1:]}
            else:
                result = {"data": history[:2], "nextCursor": "second-page"}
        else:
            raise AssertionError(method)
        print(json.dumps({"id": request["id"], "result": result}), flush=True)


def main(args):
    root = Path.home()
    home = Path(os.environ["CODEX_HOME"])
    with (root / "commands").open("a") as log:
        print(json.dumps(args), file=log)
    match args:
        case ["app-server", "--stdio"]:
            serve(home, json.loads((root / "history").read_text()))
        case ["app-server", "daemon", action] if action in ("version", "start"):
            if action == "version" and (root / "stopped").exists():
                return 1
            print(json.dumps({"socketPath": str(root / "daemon.sock")}))
        case ["agents", *_]:
            return 0
        case _:
            raise AssertionError(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
