# codex-resume-all

Open saved local Codex chats from multiple logins in **one native Command Center**. Switch projects with the keyboard in the same terminal. Your existing terminals can stay open.

The [native resume picker](https://github.com/openai/codex/pull/58918) filters newer chats by account. This independent helper requests interactive history from one Codex home and reopens eligible chats by their original IDs. It leaves `codex resume` and `/resume` unchanged.

> [!IMPORTANT]
> Only load histories you're authorized to use with the active account. Your next message can include earlier conversation context. The preview prints local chat titles and project paths, so treat its output as private.

## Install

Use a signed-in [Codex CLI](https://developers.openai.com/codex/cli/) on your PATH, Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/getting-started/installation/). The tested environment is Linux with Codex CLI 0.179.0 and Python 3.12–3.15. The helper relies on Unix sockets and the [experimental Codex app-server protocol](https://learn.chatgpt.com/docs/app-server).

```sh
uv tool install git+https://github.com/dawumnam/codex-resume-all@v0.2.0
codex-resume-all --version
codex-resume-all --dry-run
```

Review the preview, then run this in the terminal where you want to work.

```sh
codex-resume-all
```

| Action | Keys |
| --- | --- |
| Select a chat | ↑ or ↓, then Enter |
| Return focus to the Command Center | Ctrl+X, then A |
| Search the list | F3 or / |

The command opens [Codex's own interface](https://learn.chatgpt.com/docs/developer-commands?surface=cli). It doesn't need tmux or create extra windows. To uninstall the tool, run `uv tool uninstall codex-resume-all`.

## Choose a profile

The default is `~/.codex`. Set `CODEX_HOME` to the local history you want to use. The helper checks the selected home against both Codex connections.

```sh
export CODEX_HOME="$HOME/.codex0"
codex-resume-all --dry-run
codex-resume-all
```

If you use a separate launcher, [examples/codex0](examples/codex0) shows how to add `codex0 resume-all` while passing every other invocation through to Codex. It clears an inherited `CODEX_SQLITE_HOME` for that profile. Installing the package leaves existing launchers alone.

## What happens on startup

1. A temporary Codex process reads the saved login and lists local CLI and editor chats. The helper excludes archived, ephemeral, child, attached, and noninteractive threads. It deduplicates repeated history entries by ID.
2. The helper checks which chats the shared Codex server already has loaded. A preview stops here without starting a persistent daemon, opening the interface, or resuming any chats. Codex can contact its own services during sign-in checks.
3. A full launch starts the local daemon if necessary. Before each batch and before opening the interface, the helper checks the server login and workspace against the original login. It stops further loading if those values change.
4. The helper resumes up to six chats at a time. It opens the Command Center once, uses each chat's saved directory, and keeps subscriptions alive while the interface runs. The native UI may also show other tasks it already knows about.

The helper sends no prompts, starts no model turns, and never answers approval requests. It leaves chat ownership and account settings intact. It doesn't stop other Codex clients. An interrupted load can leave already resumed chats in the shared server until Codex unloads them.

**Identity checks depend on the provider.** For ChatGPT, the helper compares the reported user ID or email and the workspace ID or name when available. It stops if Codex cannot identify the ChatGPT user. For providers that only report an authentication method, such as API-key logins, it warns that it cannot compare individual credentials.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| The server and saved login differ | Finish active work first. Run `codex app-server daemon restart` with the same `CODEX_HOME`, then retry. |
| A chat is locked | Finish or close it in the other client. On Linux, `lslocks` helps the preview detect this condition. Codex enforces its own writer locks. |
| A project directory is missing | Restore the directory or run `codex resume <id>` to choose a working directory. |
| A chat is absent | Check the selected profile and archive status. Codex may reject that chat under the active login. |
| Loading times out or the protocol changes | Check `codex --version` and run the preview again. The helper bounds each request batch to 45 seconds and each response to 32 MiB. |

If a chat is unavailable, you can still use the others. On exit, status 0 means success, 1 indicates a partial restore or an error, and 2 indicates a usage error. The helper also propagates failures from the native interface.

## Development

```sh
git clone https://github.com/dawumnam/codex-resume-all.git
cd codex-resume-all
./scripts/check
uv audit --locked
```

The check script verifies the lockfile, formatting, lint, types, tests, source distribution, and a clean wheel installation. The tests use isolated profiles, temporary Unix sockets, and a CLI double. They require no Codex credentials. Run just the tests with `uv run --locked python -m unittest discover -s tests -v`.
