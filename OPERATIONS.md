# Operations

## Orient

1. Read the user request and repository instructions.
2. `bin/pipeline orient --member <label>` prints Git, bindings, transport
   with every member's focus, your resume cursor and handoff, review state,
   and the newest artifacts in one digest. `status` shows the same without a
   member view; `--verbose` adds historical unresolved FAILs; `--json` is
   machine-readable.
3. For shared work follow the [team instructions](AGENTS.md#work).

## Verify

```bash
bin/pipeline check --fast
bin/pipeline check
bin/pipeline preflight
```

`check --fast` validates bindings, review policy, and mailbox health; `check`
also runs the full suite and requires at least one executed test, ignoring
inherited `PYTEST_ADDOPTS` and `PYTEST_PLUGINS`. A green check proves only
the paths it executed.
`preflight` exits nonzero until every checked binding and handshake passes;
app bundle and native discovery checks run on macOS by default and anywhere
with `--desktop`.

## Formal review

For a change that needs a verdict, the author runs `review publish` at
the candidate head. The assigned reviewer runs `review accept` on that
request with [one input](.agents/skills/formal-review/verification-report-format.md).
Both subjects default to the reviewed commit ID. Follow the
[assignment and correction rules](.agents/skills/formal-review/SKILL.md).

Run `review land-check` before landing. Keep the reviewed commits intact
with a fast-forward or merge commit.

`status` and `check` describe mailbox health. `check admission` evaluates an
explicit range with the code in the current checkout; the PR workflow runs the
gate from the trusted base without executing candidate code, so land
prerequisite gate changes before changes that rely on them. A historical FAIL
whose request is gone is an advisory, not a veto.

## Troubleshoot

- Missing team tool: reopen the repository in the app and run `preflight`.
- AGY not connected: refresh the workspace `pipeline-team` plugin and approve
  the exact `mcp(pipeline-team/*)` permission.
- Queued but unacknowledged: continue independent work; do not infer assent.
- Store refusal: restore owner-only, non-symlinked state under the Git common
  directory's `pipeline-team` entry.
- Artifact refusal: run `review validate` and fix the reported binding, range,
  identity, or evidence error.
