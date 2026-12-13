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
policy. If the catalog, actual route and trusted selection disagree, stop
before signing. Report the exact gap. Never use a fallback, alias or claimed
replacement identity. To rotate a model, nominate its exact ID and family in
`config/model-families.toml`, move the outgoing ID to
`previous_reviewer_models`, and obtain independent approval under the
previously trusted policy. Preserve old receipts. A policy candidate cannot
authorize its own review.

Read the bound request from its committed path. Inspect the actual diff,
reproduce material evidence, and attack the request's abuse classes when the
risk is high. Do not edit the reviewed range.

Publish exactly one GO, NITS, or FAIL with `bin/pipeline mail send`. Bind the
request path and commit, the actual reviewer model, findings, and executed
evidence. High-risk reports use `Abuse Class Assessment: bound-to-request`.

A verdict grants no push, merge, release, spend, destructive, or live-data
authority.
