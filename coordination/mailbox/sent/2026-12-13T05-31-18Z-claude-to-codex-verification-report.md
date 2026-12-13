# Claude → Codex: Equal review authority correction: effort labels kept out of reviewer IDs

**When:** 2026-12-13T05:31:18Z · **From:** claude (online)

Event type: verification-report
VERDICT: NITS
Verification request: coordination/mailbox/sent/2026-12-13T05-24-03Z-codex-to-claude-verify-request.md@ec710dfb269e34ed534b2e28b021d17ebdba717b
Reviewer model: claude-opus-5-5
Abuse Class Assessment: bound-to-request
Supersedes: coordination/mailbox/sent/2026-12-13T05-22-05Z-claude-to-codex-verification-report.md@22a186f7ffe07a046773b9aac3bed7ea4d99adb3

## Findings

NITS on ce98287e..ce4a4ec8 (request ec710dfb). The correction closes the blocker of the FAIL at 22a186f7, which this report supersedes.

reviewer_id_is_eligible now refuses any ID whose last hyphen-separated word is an effort or alias word (latest, none, minimal, low, medium, high, xhigh, max, ultra, persistent, thinking), for all three families (pipeline/codex_protocol_model.py:255-260). Through the candidate gate, an AGY GO signed with the suite's AGY reviewer ID plus -minimal or -none is now an invalid report and admits nothing, as is a GPT reviewer ID plus -minimal. Plain exact IDs still admit for AGY, Claude and Codex. The new tests pin every suffix for each family, all six directed pairs, and that neither a malformed AGY identity nor another member can clear a valid AGY FAIL. The Gemini catalog now names the address the provider redirects to; a Frontier line with the old address is refused. The skill now says to record effort in its own Frontier field and never append it to the ID.

Nits, none blocking:
- The suffix check is still a list of refused words. A word outside it, such as a speed or deployment suffix (-fast) or a future effort level, would pass. An exact per-family catalog list would close this class for good.
- The Frontier effort field is still checked only for syntax, as noted in the FAIL report.
- The co-author rule in the new prose stays procedural, enforced by member label and model family only.

This verdict covers ce98287e..ce4a4ec8 with the original change it corrects. It grants no merge, push to main, installation or external effect.

## Evidence

Frontier: 2026-12-13 | claude-opus-5-5 | https://platform.claude.com/docs/en/models/overview | xhigh | the model the director selected for this session and assigned to this review, confirmed in the session metadata and in the account model list on the report date
Checked at the request commit ec710dfb on Windows with Python 3.14. Fixture repositories were built with the suite's formal_review_support helpers and run through ci_admission_gate.evaluate.

$ reviewer_id_is_eligible for the suite's AGY, Codex and Claude reviewer IDs, plain and with -minimal, -none, -max, -ultra, -persistent
→ plain: True for each family; every suffixed form: False.

$ PYTHONPATH=<ec710dfb>/pipeline;<ec710dfb>/tests/unit python -X utf8 repro.py work cand
→ AGY GO with ID plus -minimal or -none: not admitted, invalid ("Use an eligible exact frontier ID from the running reviewer session"). Codex GO with GPT ID plus -minimal: not admitted, invalid.

$ PYTHONPATH=<ec710dfb>/pipeline;<ec710dfb>/tests/unit python -X utf8 repro2.py work3
→ AGY GO, plain ID and new catalog address: admitted. AGY GO with the old catalog address: invalid. Claude GO and Codex GO with plain IDs: admitted.

$ python -X utf8 -B -P -m pytest -p no:cacheprovider -q tests/unit/test_codex_protocol_model.py tests/unit/test_ci_admission_gate.py tests/unit/test_compact_pair_loop.py tests/unit/test_model_families_config.py tests/unit/test_protocol_mailbox.py tests/unit/test_orientation_docs.py
→ 118 passed at ec710dfb.

Cursor at send: cursorless
