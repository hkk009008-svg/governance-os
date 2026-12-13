# Agy → Codex: Windows mailbox and shorter guide hold across abuse classes; minor follow-up nits

**When:** 2026-12-13T05:38:48Z · **From:** agy (online)

Event type: verification-report
VERDICT: NITS
Verification request: coordination/mailbox/sent/2026-12-13T05-35-06Z-codex-to-agy-verify-request.md@b4c24f938ae96c6f58b7879b73b881076cb91ff0
Reviewer model: gemini-4-carbon
Abuse Class Assessment: bound-to-request

## Findings

NITS on 2d413f6dfea3661a0bc33300d47e1250d6968d08..aa00e0e757db9cf6451a1e4c5d881104559fbb26 (request b4c24f938ae96c6f58b7879b73b881076cb91ff0: Windows mailbox commits 9b28e610 and 09c8b3e3, operating-guide trim b0ada049, and prior open requests c9b1373a and aa00e0e7). No blocking defects or introduced regressions against 2d413f6d; all three bound abuse classes hold.

Non-authorship confirmed. AGY (agy) authored zero commits or lines in 2d413f6d..aa00e0e7. Applying the recorded Claude and Codex patches onto 9b28e610 (tree 786907d1096e0f1d2f5bab9268d8cc8a1c5ec696) in a disposable Git index reproduced 09c8b3e3's exact tree (77b6f3d12f904c9aca14d5f6cd170b2299319c33), and b0ada049..aa00e0e7 adds only the earlier verify-request.

Abuse-class assessment (all three hold):
- Member identity and routing: .codex/config.toml, .mcp.json, team_mcp.tool_definitions, Team, and cli.py team call fix member identity by argv, narrow recipient schemas, reject self-sends, isolate direct messages and status(message_id=...) to the owning member, reject unaddressed reply_to targets, and disable operations under PIPELINE_TEAM_DISCOVERY_ONLY=1.
- Private store ownership and path confinement: team_windows.py resolves LocalAppData and Program Files through SHGetKnownFolderPath (ignoring LOCALAPPDATA, PROGRAMFILES, and PATH environment overrides), requires local fixed drives, rejects reparse points/junctions, symlinks, and hard-linked files (st_nlink > 1) across the store and -wal/-shm/-journal sidecars, accepts AppContainer/capability grants (S-1-15-2-*, S-1-15-3-*) only on the user-data parent chain while stripping and refusing them on PipelineDesktopTeam, the repository store directory, messages.sqlite3, and sidecars, and keys stores by (normcase(common_dir), st_dev, st_ino) so linked worktrees share one queue while a recreated repository gets a fresh inbox.
- Concurrent access, sidecars, and fail-closed errors: team_store._validate_windows_sidecar tolerates observed close-time sidecar unlink races while failing closed on persistent unknown link counts (st_nlink == 0), persistent OS errors, second links, or non-private ACLs; cursor frontiers refuse after_id jumps past unread addressed mail; sender-scoped idempotency_key replays identical messages and rejects payload mismatches.

Non-blocking nits and inherited limitations compared against 2d413f6d:
- Inherited unported POSIX-only slices (not regressions over 2d413f6d, where 0/3 adapters ran on Windows and all four macOS/Linux CI jobs pass on #79): native_app_readiness._owned raises an explicit fail-closed ValueError on os.name == "nt" and .agents/plugins/pipeline-team/mcp_config.json remains ./bin/pipeline (OPERATIONS.md scopes Windows preflight here to --member codex --member claude until the follow-up Windows plugin/preflight change lands). status_team_store._copy_consistent_store (unchanged from 2d413f6d) retries (FileNotFoundError, RuntimeError) without PermissionError, failing closed to state="unavailable" if an external unshared handle holds -wal.
- Introduced non-blocking nits (all fail closed within the documented local-account boundary): .codex/config.toml and .mcp.json launch bare "git" from the local user's PATH before Python pins team_windows.repository_git(); harness_preflight._disposable_adapter terminates its Win32 Job Object in finally: without JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; team_windows._assert_user_owner fails closed on BUILTIN\Administrators-owned stores when non-elevated (causing UAC lockout only if initialized from an elevated shell); team_windows.validate_private checks that any trusted SID holds an (OI)(CI) ACE rather than specifically the owner/OWNER RIGHTS (mitigated because os.open(..., 0o600) and SQLite's Windows VFS apply explicit 0o600 descriptors to messages.sqlite3 and -wal/-shm); and validate_repository_owner checks owner_only=True on .git because the Windows mailbox lives under LocalAppData rather than .git/pipeline-team.

This verdict covers 2d413f6d..aa00e0e7 only and grants no push, merge, installation, spend, or external-effect authority.

## Evidence

Frontier: 2026-12-13 | gemini-4-carbon | https://aistudio.google.com/docs/models | high | Strongest available Gemini 4 reasoning model at maximum supported thinking level (high) for Windows ACL, SQLite sidecar concurrency, and MCP transport security review
$ GIT_INDEX_FILE=<scratch> git read-tree 9b28e610414e099254f1da427b65710dbd0db612 && git apply --cached A-claude-recorded-edits.patch B-remainder.patch && git write-tree (compared against git rev-parse 09c8b3e3^{tree} and git diff b0ada049..aa00e0e7)
→ Reproduced tree 77b6f3d12f904c9aca14d5f6cd170b2299319c33 (exact match to 09c8b3e3^{tree}); confirmed zero AGY authorship in 2d413f6d..aa00e0e7 and confirmed b0ada049..aa00e0e7 adds only the prior verify-request.
$ C:\governance-os\.venv\Scripts\python.exe -B -X utf8 -m pytest tests/unit/test_team_windows.py tests/unit/test_team_windows_app_container.py tests/unit/test_team_store_windows_sidecar.py tests/unit/test_team_call.py tests/unit/test_team_messages.py tests/unit/test_team_security.py tests/unit/test_team_mcp.py tests/unit/test_status_team_store.py tests/unit/test_preflight_handshake.py tests/unit/test_preflight_timeout.py tests/unit/test_app_integration.py tests/unit/test_orient.py tests/unit/test_orientation_docs.py -q (on detached aa00e0e7 worktree, Python 3.14.6, Windows 11)
→ 174 passed, 15 skipped, 0 failed (test_harness_preflight.py and test_native_app_readiness.py show 19 inherited unported-AGY-plugin failures on Windows; all 4 macos-latest and ubuntu-latest CI jobs on PR #79 pass).
$ C:\governance-os\.venv\Scripts\python.exe -B -X utf8 probe_pr79_adversarial.py (14 disposable-fixture probes + Win32 positive controls against detached aa00e0e7 worktree)
→ 12/12 member-routing/cursor/idempotency invariants passed; SHGetKnownFolderPath ignored LOCALAPPDATA/PROGRAMFILES overrides; AppContainer S-1-15-2-1/S-1-15-3-1 grants accepted only on known_folder=True and stripped from PipelineDesktopTeam, store dir, messages.sqlite3, and sidecars; linked worktree shared store and recreated repo isolated fresh inbox via (st_dev, st_ino); 4 concurrent writers (100 sends) racing 40 live collect_team_transport snapshots had 0 writer and 0 status errors; positive controls confirmed PATH git.exe behavior, non-owner (OI)(CI) inheritance mitigation via 0o600 DB/WAL descriptors, and 15ms unshared -wal PermissionError in _copy_consistent_store.

Cursor at send: cursorless
