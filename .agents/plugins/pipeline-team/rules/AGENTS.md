# Antigravity (AGY) team adapter

The workspace `pipeline-team` plugin binds Antigravity to member label `agy` on the shared repository-scoped mailbox (`team_status`, `team_wait`, `team_send`).

If a Windows session opened before the MCP adapter reloaded, or when collaborating from another repository (e.g., AutoMarket), run:

```powershell
python C:/governance-os/pipeline/cli.py team call --repo-root C:/governance-os --member agy team_status
```

Add `--stdin` and pipe a UTF-8 JSON object for `team_wait` or `team_send`; see [Windows instructions](../../../../docs/windows.md#one-shot-team-calls).

Member labels are routing identifiers, not cryptographic attestation. AGY may author, test, challenge, and sign formal review verdicts under the same rules as Codex and Claude; no member signs a range it helped write (`AGENTS.md`, `DECISIONS.md` D4).
