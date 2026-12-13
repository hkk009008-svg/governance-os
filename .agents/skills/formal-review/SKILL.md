---
name: formal-review
description: Use only for an independent GO, NITS, or FAIL review of one exact committed range.
---

# Formal review

Routine work needs no role or mailbox artifact. Use this skill only when the
risk class requires formal review and the desktop task directly assigns
reviewer responsibility for the exact range.

Before each review, check the [OpenAI](https://developers.openai.com/api/docs/models)
or [Claude](https://platform.claude.com/docs/en/models/overview) catalog,
availability in the actual account and relevant task results. Choose the
strongest current frontier model for this work in an eligible independent
family. Verify the running session's exact provider ID and supported effort.
Record the catalog check date, source, choice and effort in Evidence.

Compare that ID with `active_reviewer_models` in the trusted integration
policy. For ordinary reviews, stop before signing if the catalog, actual
route and trusted selection disagree. Report the gap. Never substitute
another model silently or change the reported identity.

For a reviewer rotation, register the new ID and family in
`config/model-families.toml`, include the ID in `active_author_models` and
replace the family's selection in `active_reviewer_models`. Move the prior
reviewer to `previous_reviewer_models`. Author eligibility is separate.
Keep the registered family for historical receipts.

Only the previously trusted selection may review the rotation itself.
Require a direct assignment for this transition and verify that the
reviewer actually runs the trusted ID. Record both selections, the actual
model and any catalog disagreement. If no independent reviewer can run
an admitted ID, leave the review open. A candidate cannot authorize itself.
From a separate trusted checkout use `bin/pipeline review accept --repo-root
<candidate-checkout>` with the bound request, findings and evidence. Check
the resulting chain with the trusted gate. After integration, new approvals
must use the new selection. Preserve existing reports.

Read the bound request from its committed path. Inspect the actual diff,
reproduce material evidence, and attack the request's abuse classes when the
risk is high. Do not edit the reviewed range.

Publish exactly one GO, NITS, or FAIL with `bin/pipeline review accept`. Bind the
request path and commit, the actual reviewer model, findings, and executed
evidence. High-risk reports use `Abuse Class Assessment: bound-to-request`.

A verdict grants no push, merge, release, spend, destructive, or live-data
authority.
