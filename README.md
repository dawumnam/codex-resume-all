# codex-resume-all

Bring saved local Codex chats from multiple accounts into **one native Command Center**. Run one command in your terminal, then switch between projects with the keyboard.

The [Codex resume picker](https://github.com/openai/codex/pull/58918) filters recent chats by account. This independent helper asks the local Codex app server for eligible chats in one Codex home and resumes them by their original IDs. It leaves `codex resume` and `/resume` unchanged.

## Quick start

You need a signed-in [Codex CLI](https://developers.openai.com/codex/cli/) on your PATH, Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/getting-started/installation/). Tested on Linux with Codex CLI 0.179.0. The helper uses Unix sockets and the experimental Codex app-server API.

```sh
uv tool install git+https://github.com/dawumnam/codex-resume-all
codex-resume-all --dry-run
codex-resume-all
```

The preview lists titles, directories, and any chats that are already loaded or unavailable. It leaves chats closed. Check that you recognize the projects before continuing.

| Action | Keys |
| --- | --- |
| Select a chat | ↑ or ↓, then Enter |
| Return focus to the Command Center | Ctrl+X, then A |
| Search the list | F3 or / |

The helper opens the [Codex Command Center](https://learn.chatgpt.com/docs/developer-commands?surface=cli) in the current terminal. You can leave existing terminals open. No tmux setup is required.

## Choose a Codex home

By default the command uses `~/.codex`. Set `CODEX_HOME` to use another local history.

```sh
export CODEX_HOME="$HOME/.codex0"
codex-resume-all --dry-run
codex-resume-all
```

If you use a separate launcher, [examples/codex0](examples/codex0) shows how to add `codex0 resume-all` while forwarding every other invocation to Codex. Installing the package leaves existing launchers alone.

## What gets loaded

- The helper requests unarchived, interactive CLI and editor chats from the selected home. It skips ephemeral chats, attached threads, and noninteractive jobs. The native interface may also show other tasks it already knows about.
- It reuses loaded chats and resumes the remaining ones in small batches. It preserves session IDs and uses each chat's saved working directory. It sends no prompts and starts no model turns.
- It checks the saved login against the shared server before loading chats. If needed, it starts the local Codex daemon. It keeps the resumed chats subscribed while the interface is open.
- Each chat keeps its creator metadata. Reopening a local chat does not transfer ownership or merge accounts. **Follow-up messages use the active login.** Only open histories you are authorized to use with that account. The preview can expose local project names and paths in terminal output.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| The server and saved login differ | Finish active work, then run `codex app-server daemon restart` with the same `CODEX_HOME` and retry. |
| A chat is locked | Finish or close it in the other client. The helper leaves that process running. |
| A project directory is missing | Restore the directory or use native `codex resume <id>` to choose a working directory. |
| A chat is absent | Check the selected home and archive status. Codex can reject a resume request under the current login. |

Run `codex-resume-all --dry-run` to check again. The command returns a nonzero exit status if a chat could not be restored. If other chats are available, you can still use them before the command exits.

## Development

```sh
git clone https://github.com/dawumnam/codex-resume-all.git
cd codex-resume-all
uv run --locked python -m unittest discover -s tests -v
uv build
```

The tests use synthetic sessions and local test doubles. They require no Codex credentials.
