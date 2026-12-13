# Architecture

Pipeline connects three interactive desktop apps to one repository without a
standing hierarchy. Four layers:

## 1. Desktop bindings

| App | Binding | Member label |
|---|---|---|
| Codex | `.codex/config.toml` | `codex` |
| Claude | `.mcp.json` | `claude` |
| AGY | `.agents/plugins/pipeline-team/` | `agy` |

Each runs `git --exec-path=./pipeline pipeline-team --member <label>`.
Labels select message routes; they are not app or model attestation, because
any process under the same local account can edit local state.

## 2. Team transport

`pipeline/team*.py` provide three MCP tools: `team_status` (presence, focus,
pending counts, the caller's resume cursor and handoff, sent previews),
`team_send` (bounded text under a sender-scoped idempotency key), and
`team_wait` (messages after a cursor; advancing acknowledges through it, and
skipping unread mail is refused). Semantics and limits live in the tool
descriptions. The SQLite store sits under the Git common directory on POSIX
and in the user's private LocalAppData on Windows; linked worktrees share it.
It refuses links, replaced files, and files other users can reach, which
guards against other OS users and accidents, not the repository owner. No
message state grants authority.

## 3. Repository work

`bin/pipeline` dispatches deterministic commands through `pipeline/cli.py`,
which puts only `pipeline/` on `sys.path`. `git_runner.py` runs review Git
commands without global or system configuration; `safe_io.py` reads artifacts
as bounded regular files without following links and provides exclusive
creation and the writer lock. `orient` and `status` are read-only digests;
`status` caches review state per repository fingerprint; `check` and the gate
never read it. `preflight` checks bindings and adapter handshakes.

## 4. Formal review and admission

When the risk class requires it, the author publishes one exact-range
`verify-request` and an independent member one bound `verification-report`
(GO, NITS, or FAIL), both through the fixed writer (`mailbox_writer.py`) into
`coordination/mailbox/sent/`, append-only.

`protocol_mailbox.py` owns the artifact grammar (names, envelope, LF lines,
size). `compact_pair_loop.py` validates header fields, range ancestry,
publisher and model-family bindings, evidence, finding references, and
supersession, by structure alone or also against today's model admission.
`ci_admission_gate.py` requires exact high-risk coverage for every commit
that touches an authority surface (matched case-insensitively), inspects
every parent diff so no commit can hide a mutation, and vetoes a second
spelling of an existing path. A merge inherits coverage only as a byte-clean
landing of the reviewed chain.

## Authority boundary

Review establishes evidence about code. It never authorizes push, merge,
release, spend, destructive action, or live-data mutation.
