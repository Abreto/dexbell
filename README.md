# DexBell

[简体中文](README.zh-CN.md)

Send tasks to new or existing Codex Desktop threads and get replies in your terminal.

DexBell is an independent third-party project, unaffiliated with OpenAI.

DexBell has been tested only on macOS. Native Windows is not currently supported.

## Install with an agent

Copy this line to your agent.

```text
Confirm that the system is running macOS and that python3 is version 3.11 or later, then install bin/dexbell from https://github.com/Abreto/dexbell as ~/.local/bin/dexbell (mode 755), ensure ~/.local/bin is on my PATH, and report the result of dexbell --help. Do not send tasks to Codex.
```

## Setup

DexBell is a single macOS-first script using only the Python 3.11+ standard
library. Codex Desktop and the Codex CLI app-server daemon must share
`CODEX_HOME` (default `~/.codex`). Git is required for `--worktree`.

Run `./bin/dexbell --help` directly from this checkout. If the daemon is
stopped, start it with `codex app-server daemon start`.

Optionally, install `dexbell` on your local `PATH` for use from any directory.

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 bin/dexbell "$HOME/.local/bin/dexbell"
export PATH="$HOME/.local/bin:$PATH"
```

The `export` above applies to the current shell. If needed, add it to your
shell startup file for future sessions.
You can now replace `./bin/dexbell` with `dexbell` in the examples below.

## Start with read-only commands

Replace the sample ID with one from `list` before running `show`.

```sh
./bin/dexbell list --limit 5
./bin/dexbell list --cwd . --json
thread=11111111-1111-4111-8111-111111111111
./bin/dexbell show "$thread" --turns 2
```

You can also use a unique ID prefix (at least eight characters), an exact
name or a unique name fragment. `list --cwd` includes linked worktrees.
`show` omits the thread preview. `show --full` adds commands, changed paths
and tool calls in text mode.

## Send a task to Desktop

These examples submit real work. Check the target before sending.

```sh
./bin/dexbell send "$thread" --message 'Summarize the open questions.'
./bin/dexbell wait "$thread" --timeout 600
```

`send` queues the message and wakes Desktop. If the daemon already holds the
thread, the message runs there. `--no-wake` skips the wake request. Use
`--message-file FILE` for UTF-8 files or `--message-file -` for stdin.

`wait` follows the local rollout file and queue until the thread is idle.
It ignores subagent turns and prints the last reply, which may belong to
another queued message.

## Create a thread

```sh
./bin/dexbell new --cwd . --name "Café notes" --read-only \
  --message 'Summarize the README in three sentences.'
```

`new` defaults to `:workspace`. `--read-only` selects `:read-only`. Desktop
inherits settings from the last turn, so DexBell runs **one extra model
turn** to record permissions and reasoning effort. This seed counts toward
usage. DexBell waits for the daemon to release the thread (often about a
minute), then queues the task and wakes Desktop. With `--no-seed`, Desktop
may use default settings.

In a Git repository with a commit, `--worktree` creates a detached worktree
at `HEAD` under `$CODEX_HOME/worktrees` and records the thread as its owner.
Use `--base REF` to change the starting point or `--branch NAME` to create a branch.

## Run on the daemon

`--headless` skips the seed, queue and Desktop wake. Desktop-only tools such
as the built-in browser are unavailable. Add `--wait` for that turn's final
reply. Run the second command once the first turn has finished.

```sh
./bin/dexbell new --cwd . --name "Glossary review" --read-only \
  --headless --wait --timeout 300 --message 'List three key terms in README.md.'
./bin/dexbell send "Glossary review" --headless --wait --json \
  --message 'Define each term in one sentence.'
```

`send --headless` inherits the thread's permissions. It refuses busy or
queued threads and respects the writer lock. If Desktop holds the lock,
use ordinary `send` after confirming the task was never submitted. DexBell
leaves approval policy and reviewer selection to Codex and declines any
approval requests it receives.

## Results and recovery

| Exit | Meaning |
| --- | --- |
| 0 | Command finished. A completed wait can report a failed or interrupted turn. |
| 1 | Command error, including a failed wake after queueing. |
| 2 | Wait timeout or argument parsing error. |
| 130 | Keyboard interrupt. |

All commands except `open` accept `--json`. Results go to stdout and
diagnostics to stderr. Check `queuedId` and `woke` for a handoff, `idle` and
`lastTurn` for `wait`, or `turn.status`, `turn.error` and
`turn.lastAgentMessage` for `--headless --wait`. Both waits default to three
hours. `--timeout 0` waits indefinitely. A headless timeout returns
`turnId` with `turn` set to `null`.

**If wake fails after queueing, do not resend.** Use the thread ID in the
diagnostic with `./bin/dexbell open THREAD_ID`. This opens the existing
thread without adding another message. DexBell never retries submissions
automatically. Work can continue after a timeout or disconnect. Check
`show` or resume monitoring with `wait` before submitting anything else.

## Compatibility and privacy

DexBell uses experimental app-server methods over a local Unix socket.
Codex updates can change the protocol, rollout events or `codex://` links.
`DEXBELL_OPEN` overrides macOS `open`. `DEXBELL_POLL_SECONDS` controls
polling for `new` and `wait` (default 3 seconds).

Codex may send tasks to its configured model provider. Output and JSON can
contain private messages, paths and commands. Review them before sharing.
Use stdin to keep prompts out of shell history.

Run `python3 -B -m unittest discover -s tests -v` for local tests with a
fake daemon, isolated Codex home and temporary Git repositories.

[MIT License](LICENSE)
