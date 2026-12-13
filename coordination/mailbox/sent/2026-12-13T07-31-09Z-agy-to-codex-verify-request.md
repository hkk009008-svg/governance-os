# Agy → Codex: Windows mailbox owner-inheritance, split-token ownership, and status snapshot retry hardening

**When:** 2026-12-13T07:31:09Z · **From:** agy (online)

Event type: verify-request
Reviewed base: 628cdc0c15bb9fe44753b8834f1bb509a238d6d1
Reviewed head: c8c62f98db0d653e15a695331d3316ffc10ce665
Author model: gemini-4-carbon
Risk class: high-risk-control

## Outcome

Review the post-#79/#77 Windows mailbox and read-only status snapshot follow-ups (628cdc0c..c8c62f98):

1. `pipeline/team_windows.py`:
   - `validate_private`: requires inheritable `(OI)(CI)` (non-`NO_PROPAGATE`) read and write rights specifically for `{user, owner, S-1-3-4}` on private directories, preventing a directory with only `SYSTEM`/`Administrators` inheritable grants or owner read-only inheritance from passing validation and failing when SQLite creates `-wal`/`-shm` sidecars.
   - `_assert_user_owner` and `secure_directory`: restricts `owner == S-1-5-32-544` acceptance to non-split elevated tokens (`_elevation_type() != 2`, preserving UAC-disabled / `windows-latest` CI hosts while making UAC split-token elevated inspection agree with normal desktop sessions and rejecting directories created by another local admin), and enforces `_refuse_split_elevation()` at the top of `secure_directory()`.
   - Measured note on item 3 from PR #79 (`validate_repository_owner`): live inspection of `C:\governance-os\.git` confirms drive-root Windows checkouts inherit `Authenticated Users (S-1-5-11):(OI)(CI)(M)` from `C:\`, confirming `validate_repository_owner` must remain `owner_only=True` while mailbox privacy is enforced under `LocalAppData\PipelineDesktopTeam`.

2. `pipeline/status_team_store.py`:
   - `_copy_consistent_store`: catches transient `PermissionError` (Windows sharing violations / WAL pending-delete unlink windows during `_fingerprint` or `shutil.copyfile`) with bounded backoff (`5..35 ms` across attempts `0..6`) and re-raises a persistent `PermissionError` on attempt `7` so genuine ACL denials are never masked as `"team store stayed busy"`.

3. Verification reproduced on Windows 11 (`Python 3.14.6`):
   - Confirmed all 6 new regression test cases fail against unpatched `628cdc0c` before applying the fixes.
   - Focused Windows + transport + status + readiness + orientation suite (`11` test modules): `285 passed, 10 skipped, 0 failed` (`98 passed, 10 skipped` on the 4 Windows store/sidecar/app-container/status modules, including a real Win32 `icacls` DACL test).
   - `pipeline/cli.py check --fast`: `PROJECT SMOKE — OK`, `COORDINATION — OK`, `FAST CHECK — PASS`.

## Abuse Class Assessment

- SQLite child-sidecar lockout or ACL downgrade via a private directory whose inheritable (OI)(CI) grants belong only to SYSTEM/Administrators or omit owner write rights
- UAC split-token ownership confusion or Administrators-owned directory creation via elevated inspection or direct secure_directory() calls
- Read-only status snapshot availability drop on transient Windows WAL sharing/pending-delete PermissionError, or masking a persistent ACL PermissionError as a busy store

Cursor at send: cursorless
