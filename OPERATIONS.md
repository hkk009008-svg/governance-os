# Operations

Windows specifics are in [docs/windows.md](docs/windows.md).

## Orient

Follow `AGENTS.md` Start. `status` is `orient` without a member view;
`--verbose` adds historical unresolved FAILs and `--json` is for machines.

## Verify

```bash
bin/pipeline check --fast
bin/pipeline check
bin/pipeline preflight
```

`check --fast` validates bindings, review policy, and mailbox health; `check`
also runs the full suite (`python -P -m pytest` without inherited
`PYTHONPATH`, `PYTEST_ADDOPTS`, or `PYTEST_PLUGINS`) and requires an executed
test. `preflight` exits nonzero until every checked binding and handshake
passes; app bundle identity is checkable only on macOS.

## Formal review

For `material-behavior` or `high-risk-control`, commit the candidate, then:

```bash
bin/pipeline review publish --help
bin/pipeline review accept --help
bin/pipeline review land-check --help
bin/pipeline check admission --base <full-sha> --head <full-sha>
```

The author runs `review publish` at the reviewed head: it composes,
validates, publishes, and commits the `verify-request` (Outcome from
`--outcome-file` or stdin) directly after that head. The non-author reviewer
checks out the request commit, reproduces the evidence, inspects the diff,
and runs `review accept`, which commits the bound `verification-report`
directly after the request. Both refuse at any other HEAD, and fail naming
the commit to remove if a Git filter or hook changed the committed bytes. Use
the actual running model; revisions need their own pair. `review land-check`
(base: `origin/main`, else `main`) confirms the chain admits and lands
byte-clean; land by fast-forward or merge, never squash. `review request`,
`review validate` (run at the HEAD the artifact will follow), and `mail send`
are the underlying steps.

`check admission` evaluates an explicit range with the checkout's code; the
PR workflow runs the gate from the default branch tip without executing
candidate code, so land gate changes first. A GO or NITS counts only if its
models are admitted today. In a range with authority commits, a FAIL over
them blocks, even after its model is retired, until a currently admitted
report supersedes it, and a structurally invalid report blocks until the
branch is rewritten without it. A historical FAIL whose request is gone is an
advisory.

## Troubleshoot

- Missing team tool: reopen the repository in the app and run `preflight`;
  meanwhile use `bin/pipeline team call` from the shell.
- AGY not connected or stale: reload the `pipeline-team` plugin and approve
  exactly `mcp(pipeline-team/*)`.
- Queued but unacknowledged: continue independent work; do not infer assent.
- Different inboxes: compare the `store` path in `team_status`.
- Store refusal: inspect the reported directory (POSIX: `pipeline-team` in
  the Git common directory, which moves with the repository; Windows:
  LocalAppData). Both require a private database and sidecars.
- Artifact refusal: run `review validate` and fix the reported error
  (Windows: [line endings](docs/windows.md#line-endings)).
- Colliding path: the range adds a second spelling of an existing name;
  rewrite the range.
