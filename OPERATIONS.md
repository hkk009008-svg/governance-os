# Operations

## Orient

Run `bin/pipeline orient --member <label>` for Git, bindings, team activity,
handoff and reviews. Use `status --json` for automation or `--verbose` for
older failures. Set your focus in `team_status`, call `team_wait` from
`resume_cursor`, and leave a handoff before stopping.

## Verify

- `bin/pipeline check --fast` checks bindings, review policy and mailbox health.
- `bin/pipeline check` adds the full suite and requires an executed test.
  It ignores inherited `PYTEST_ADDOPTS` and `PYTEST_PLUGINS`.
- `bin/pipeline preflight` checks bindings and handshakes. Native discovery
  runs on macOS or with `--desktop`.

## Formal review

For `material-behavior` or `high-risk-control`, commit the candidate, then:

```bash
bin/pipeline review publish --help
bin/pipeline review accept --help
bin/pipeline review land-check --help
bin/pipeline check admission --base <full-sha> --head <full-sha>
```

For a formal review the author runs `review publish` at the candidate
head. The independent reviewer checks out that request, inspects the diff,
reproduces the tests and runs `review accept`. Record the [frontier
selection](.agents/skills/formal-review/SKILL.md) in the existing Evidence
section. New versions in eligible families need no registry update.
Preserve the request and verdict commits. For a correction, bind a fresh
request to the changed range and explicitly supersede the earlier failure.

Run `review land-check` before landing. Fast-forward or merge the reviewed
chain. Squashing discards its reviewed commit identities.

`status` and `check` describe mailbox health. `check admission` evaluates an
explicit range with the code in the current checkout; the PR workflow runs the
gate from the trusted base without executing candidate code, so land
prerequisite gate changes before changes that rely on them. A historical FAIL
whose request is gone is an advisory, not a veto.

## Troubleshoot

On Windows use Git from `Program Files/Git` on PATH and Python 3.13+ on
PATH or in the primary checkout’s `.venv/Scripts`. From the trusted checkout
test the adapters, then use your own label if MCP is reconnecting.

```powershell
python pipeline/cli.py preflight --member codex --member claude
python -X utf8 pipeline/cli.py team call --member codex team_status
```

Use `--repo-root` from another project. Pass JSON via `--stdin`.
Compare store paths and check `reply_to` via `team_wait` to verify delivery.

- Missing tool? Reopen the project. For AGY refresh the plugin and check
  `mcp(pipeline-team/*)`.
- Store refused? Check privacy of the database and sidecars at the reported
  [store location](ARCHITECTURE.md).
- Artifact refused? Run `review validate` and correct the reported field.
