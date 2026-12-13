# Windows

Pipeline runs on Windows with the same commands and artifacts as on Linux and
macOS. This page covers what differs. Executable code outranks this prose.

## Setup

- Git for Windows installed for all users under `Program Files\Git` (2.31 or
  newer). Pipeline's Python code runs `Git\cmd\git.exe` by absolute path,
  never a `git.exe` from the current directory or `PATH`, and requires it and
  the `bin\git.exe` it starts to be real files that other users cannot write.
  That second file lives under `ucrt64` from Git for Windows 2.56, `mingw64`
  before it, `clangarm64` on ARM64, or `mingw32`; every one present is
  checked, a directory left by an upgrade included. A per-user, portable, or
  bundled Git is refused. Preflight still starts `git` by name from the
  checkout, as the apps do, and `bin/pipeline` uses the Git of the shell that
  runs it.
- 64-bit Python 3.13 or newer, which `py -3.13` picks when both are
  installed (a 32-bit Python looks in `Program Files (x86)`). The Windows
  mailbox refuses older versions; 3.11 and 3.12 run only the tests that open
  no mailbox.
- One environment per primary checkout; linked worktrees reuse it:

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install --require-hashes -r requirements-dev.txt
```

`bin/pipeline` is a POSIX shell script. From Git Bash it runs directly and
finds the primary checkout's `.venv` from a linked worktree too; when `.venv`
is absent it says so on stderr and falls back to `python.exe` on PATH. From
PowerShell, run its dispatcher with that interpreter and the same arguments.
A linked worktree has no `.venv` of its own, so look it up through Git, from
inside this checkout:

```powershell
$py = Join-Path (Split-Path (git rev-parse --path-format=absolute --git-common-dir)) '.venv\Scripts\python.exe'
& $py pipeline\cli.py status
```

From cmd, give the primary checkout's `.venv\Scripts\python.exe` by its full
path. A direct dispatcher run reads piped input and writes redirected output
as UTF-8 whatever the code page; a console keeps its own encoding.

## Mailbox

The store lives in the current user's
`%LOCALAPPDATA%\PipelineDesktopTeam\<key>\messages.sqlite3`, keyed by the
repository's Git common directory path, volume, and file ID, and protected by
an owner-only access control list. Linked worktrees share it. A moved
repository starts with an empty mailbox; the old one stays on disk.

The adapter refuses to create or open the mailbox from an elevated ("Run as
administrator") process, because files it created would belong to
Administrators. Run the apps and commands unelevated; read-only `status`
still works elevated.

## One-shot team calls

A session that opened before its MCP adapter connected can use the same
mailbox through its shell. Use your own member label and the `$py` from
[Setup](#setup):

```powershell
& $py pipeline\cli.py team call --member claude team_status
```

`team_wait` and `team_send` take their JSON arguments with `--stdin`. Windows
PowerShell 5.1 pipes text to native programs as ASCII by default, which turns
non-ASCII characters into `?`; set UTF-8 once per session first:

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'{"after_id": 0}' | & $py pipeline\cli.py team call --member claude --stdin team_wait
```

Use the `resume_cursor` from `team_status` as `after_id`; a reply's
`reply_to` there confirms delivery, and two sessions that disagree should
compare the `store` path each `team_status` reports. From another
repository, `$py` would name that repository's environment: add `--repo-root`
and give this checkout's interpreter and dispatcher by their full paths, for
example
`& C:/governance-os/.venv/Scripts/python.exe C:/governance-os/pipeline/cli.py team call --repo-root C:/governance-os --member agy team_status`.

## Antigravity

The `pipeline-team` plugin's tool cache is
`~/.gemini/antigravity/mcp/pipeline-team_pipeline-team`. Preflight compares it
byte for byte with the current tool definitions, so after a change to the tool
descriptions or schemas it reports a stale inventory until Antigravity
rediscovers the tools: reload the plugin or restart the app. Approve
`mcp(pipeline-team/*)` in the Antigravity app; preflight `--desktop` reads that
grant from `~/.gemini/config/config.json` and the CLI's grants from
`~/.gemini/antigravity-cli/settings.json`.

## Line endings

`.gitattributes` stores text as LF and marks `coordination/mailbox/sent/` as
`-text`, and every reader and writer of formal artifacts uses binary file I/O.
In a checkout made after those rules, `core.autocrlf` does not matter: the
worktree, the index, and the commit hold the same bytes.

A checkout made earlier with `core.autocrlf=true` (the Git for Windows
default) keeps CRLF copies of the published artifacts, because Git does not
rewrite files whose index entries look current. `check` and `status` then
report `formal artifact differs from committed HEAD` for each one, while
`git status` may stay clean. Refresh them once from the checkout root, with no
new artifact staged (the first command would unstage it):

```powershell
git rm -r -q --cached coordination/mailbox/sent
git checkout HEAD -- coordination/mailbox/sent
```

`git checkout` alone does nothing while the index still marks the files
current. Never stage or commit a CRLF copy of a published artifact: under
`-text` that is a rewrite, which the admission gate refuses.

Git calls that validate, stage, and gate formal artifacts ignore global and
system Git configuration. The artifact commit that `review publish` and
`review accept` make keeps your configuration for identity, signing, and
hooks; its recorded blob is compared with the validated bytes afterwards.

## Preflight

`& $py pipeline\cli.py preflight` runs all three adapter handshakes in a
disposable repository. App bundle identity is checkable only on macOS:
`--desktop` on Windows reports those rows as FAIL, so use it for the native
discovery and AGY permission rows and ignore the bundle rows.
