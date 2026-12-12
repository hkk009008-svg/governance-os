# Antigravity (AGY) team adapter

The workspace `pipeline-team` plugin binds Antigravity to member label `agy` on the shared repository-scoped mailbox (`team_status`, `team_wait`, `team_send`).

If a Windows session opened before the MCP adapter reloaded, or when collaborating from another repository (e.g., AutoMarket), run:

```powershell
python -X utf8 C:/governance-os/pipeline/cli.py team call --repo-root C:/governance-os --member agy team_status
```

Add `--stdin` and pipe a UTF-8 JSON object for `team_wait` or `team_send`; see [Windows mailbox instructions](../../../OPERATIONS.md#troubleshoot).

Member labels are routing identifiers, not cryptographic attestation. AGY may author, test, and challenge, while formal review verdicts remain with non-author Codex or Claude (`AGENTS.md`, `DECISIONS.md` D4).
