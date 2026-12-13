# Claude adapter

Read `AGENTS.md` first. The project `.mcp.json` binds this app to the member
label `claude`; the label is a route, not attestation.

If this Windows session opened before the adapter connected, reach the same
inbox from the governance checkout's shell with
`python pipeline/cli.py team call --member claude team_status`; arguments for
`team_wait` and `team_send` go through `--stdin`
([details](docs/windows.md#one-shot-team-calls)).

Claude is especially useful for large-context reasoning, architecture, and
independent review. Ground architectural conclusions in the current diff and
executed evidence. Keep ordinary work direct; parallelize only independent
work and serialize writes to shared paths.

Claude may author or independently review. Follow the shared
[formal review](.agents/skills/formal-review/SKILL.md) assignment scope.
Review each exact range separately. High-risk reviews require a different
model family. Never launch another app or provider from the shell. External
effects need exact current user authority.
