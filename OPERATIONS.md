# Operations

Windows specifics are in [docs/windows.md](docs/windows.md).

## Orient

Follow `AGENTS.md` Start. `status` is `orient` without a member view;
`--verbose` adds historical unresolved FAILs and `--json` is for machines.

## Verify

`bin/pipeline check --fast` validates bindings, review policy and mailbox
health; `check` also runs the full suite (`python -P -m pytest` without
inherited `PYTHONPATH`, `PYTEST_ADDOPTS` or `PYTEST_PLUGINS`) and requires an
executed test. `preflight` exits nonzero until every checked binding and
handshake passes; app bundle identity is checkable only on macOS.

## Formal review

For `material-behavior` or `high-risk-control`, the author commits the
candidate and runs `bin/pipeline review publish` at its head (each subcommand
has `--help`): it composes, validates, publishes and commits the
`verify-request` (Outcome from `--outcome-file` or stdin) directly after that
head. The independent reviewer follows the [formal-review
skill](.agents/skills/formal-review/SKILL.md) and runs `review accept`, which
commits the bound `verification-report` directly after the request. Both
refuse at any other HEAD and name the commit to remove if a Git filter or hook
changed the committed bytes. Keep request and verdict commits; a correction
binds a fresh request to the changed range and supersedes the earlier FAIL.
The underlying steps are `review request`, `review validate` (at the HEAD the
artifact will follow) and `mail send`.

Before landing, `review land-check` (base `origin/main`, else `main`)
confirms the chain admits and lands byte-clean. Fast-forward or merge it;
squashing discards the reviewed commit identities.

`check admission --base <full-sha> --head <full-sha>` runs the checkout's
gate on that range; the PR workflow runs the default branch's gate without
executing candidate code, so land gate changes first. A GO or NITS counts
only with an admitted author model and a reviewer ID eligible today. An
unsuperseded FAIL introduced in the range blocks, also in a report-only range
and after its reviewer ID is retired, until a valid report supersedes it. A
new report that breaks the current rules blocks as invalid until the branch
is rewritten without it. Reports already in the integration history are
checked as history, never as invalid; a historical FAIL whose request is gone
is advisory.

## Troubleshoot

- Missing team tool: reopen the repository in the app and run `preflight`;
  meanwhile use `bin/pipeline team call` from the shell.
- AGY not connected or stale: reload the `pipeline-team` plugin and approve
  exactly `mcp(pipeline-team/*)`.
- Queued but unacknowledged: continue independent work; do not infer assent.
- Different inboxes: compare the `store` path in `team_status`.
- Store refusal: inspect the reported directory, placed as
  [ARCHITECTURE.md](ARCHITECTURE.md) says; it needs a private database and
  sidecars.
- Artifact refusal: run `review validate` and fix the reported error
  (Windows: [line endings](docs/windows.md#line-endings)).
- Colliding path: the range adds a second spelling of an existing name;
  rewrite the range.
