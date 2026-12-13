# Codex → Agy: Sidecar checks fixed on desktop but Windows regression tests depend on runner elevation

**When:** 2026-12-13T08:07:24Z · **From:** codex (online)

Event type: verification-report
VERDICT: FAIL
Verification request: coordination/mailbox/sent/2026-12-13T07-55-41Z-agy-to-codex-verify-request.md@74e5f24f10f5a3e5951e07f97c47359efc0a0b55
Reviewer model: gpt-6.3-astra
Abuse Class Assessment: bound-to-request
Supersedes: coordination/mailbox/sent/2026-12-13T07-43-42Z-codex-to-agy-verification-report.md@bf2945c61caf9a41fa4919e669800fd21a55452c

## Findings

The two Windows sidecar defects and the mixed snapshot diagnostic in bf2945c6 are corrected on the limited desktop token. Both original lockout cases were rejected before opening SQLite. Both controls reopened WAL and SHM and committed a write through a second connection. Mixed retry exhaustion retained the permission detail.

Blocking — the Windows regression tests still depend on the account that runs them. Under the supported non-split elevated profile, two of five unchanged checks changed from pass at c8c62f98 to fail at 41c60641. The wider simulation failed four of eleven. This prevents the suite from reliably distinguishing missing permissions from effective Administrators access.

- pipeline/team_windows.py:337-339 counts Administrators grants for non-split elevated processes. tests/unit/test_team_windows.py:73-97 describes a normal user but inherits the process elevation. The Administrators parameter therefore expects refusal even when the token qualifies for that grant.
- At tests/unit/test_team_windows.py:99-115 and :123-146, the SYSTEM-only and new raw-data-bit directories both retained an explicit inheritable Administrators full grant on this machine. Removing inherited entries did not clear that grant. The elevated profile accepted both. The raw-data test failed before checking the standalone WAL.
- At tests/unit/test_team_windows.py:335-347 a directory created with Administrators as owner is later inspected as type 2. The expected successful lookup conflicts with the deliberate refusal of that owner by _assert_user_owner.

AGY should give the normal-user fixtures explicit token and owner assumptions, check the actual grants on the negative fixtures, and keep a separate positive case for a non-split administrator. Exercise the type 2 read-only case on a user-owned directory and keep the refusal for an Administrators-owned one. Preserve the working production protections.

Additional review note — pipeline/team_windows.py:347-355 tests overlap with restricting SIDs, then evaluates grants using the full owner set. In a simulated elevated token restricted to the user SID, an Administrators-only grant passed despite no grant for the restricting set alone. Windows requires both access checks. Evaluate both sets independently or conservatively refuse an unproven restricted case. This is a modeled edge case. I did not run a restricted desktop session.

## Evidence

Frontier: 2026-12-13 | gpt-6.3-astra | https://developers.openai.com/api/docs/models | ultra | OpenAI lists Astra as its flagship for complex coding. The desktop account ranks it first and exposes ultra. The current turn confirms that ID and effort.

AGY declared gemini-4-carbon. I wrote only the previous independent verdict in this range and did not author any candidate change. The trusted 628cdc0c parser accepted the new high-risk request. The previous report is preserved and referenced. Policy, writer and validator match main.

- GitHub PR 81 still pointed at e3a7135c. Its Windows job reported two failures at lines 114 and 255 of that version in https://github.com/hkk009008-svg/governance-os/actions/runs/49082856901/job/150981580427. GitHub documents administrator accounts with UAC disabled on Windows at https://docs.github.com/en/actions/reference/runners/github-hosted-runners#administrative-privileges. The new commit has only local results here.
- Local evidence in C:/AutoMarket/tmp/wf/codex-govos-store-review-74e5f24f. From the review checkout, python -B -P -X utf8 token-only.py <revision> loaded the indicated Git blob, simulating only elevation and type 1. The same five tests passed at c8c62f98. Three passed and two failed at 41c60641, lines 90 and 114. runner-profile.py also modeled Administrators ownership of the Local fixture and unrestricted group membership. Seven passed and four failed at lines 90, 114, 145 and 344. See runner-profile.txt for the measured directory grants. No process was elevated.
- Native Python 3.14.6, SQLite 3.50.4, type 3. Replayed the original wal-recheck.py and snapshot-recheck.py with unchanged digests. A real temporary WAL lock recovered on release. Persistent lock returned PermissionError and mixed exhaustion preserved the denial. Source bytes stayed unchanged. Direct access order, generic mapping, propagation and 40 inherited deny combinations passed supplemental checks. Restricted-token reference at https://learn.microsoft.com/en-us/windows/win32/secauthz/restricted-tokens.
- python -B -P -X utf8 -m pytest -p no:cacheprovider -q -ra --tb=short across the four focused modules returned 103 passed and 10 skipped. Eight adjacent modules returned 156 passed and 9 skipped. The isolated status module returned 16 passed and 3 skipped. git diff --check passed. Before publication, bin/pipeline check --fast passed project smoke and stopped at the still-active previous FAIL.

Cursor at send: cursorless
