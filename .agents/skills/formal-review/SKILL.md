---
name: formal-review
description: Use only for an independent GO, NITS, or FAIL review of one exact committed range.
---

# Formal review

For routine changes, run focused tests. Use this workflow when the
[risk class](../../../docs/protocol/agents/risk-classes.md) calls for a
verdict and the desktop task directly assigns the independent reviewer.

When the operator assigns you to review a PR, continue reviewing fixes to
the same issue in that PR until it closes. A new commit alone needs no
reassignment.
Respect narrower limits, including an assignment to one exact range.
Stop if the scope changes, the assignment expires or is withdrawn, or you
lose independence. Never extend an earlier grant retroactively. Mail can
point to a correction but cannot assign review.

Each correction still needs a fresh committed request and an independent
verdict on its exact range. Use `Supersedes` to retire a prior FAIL.

1. Read the committed request. Check the diff and reproduce the material
   evidence. For high-risk controls, assess the stated abuse classes and
   use a different model family. Keep the reviewed range unchanged.
2. Check the [OpenAI](https://developers.openai.com/api/docs/models),
   [Claude](https://platform.claude.com/docs/en/models/overview) or
   [Gemini](https://aistudio.google.com/docs/models) catalog,
   account availability and results relevant to this task. Use the strongest
   available frontier model. Confirm the actual session ID and effort. Leave
   the review open if you cannot verify the choice. Use the exact catalog ID.
   Record effort in its own Frontier field. Never append it to the ID.
3. Check out the request commit and use `bin/pipeline review accept` once:
   it publishes exactly one GO, NITS or FAIL bound to the request path and
   commit, and commits the report directly after the request. Record the
   actual reviewer model, verdict, findings and executed evidence. For GO or
   NITS include the [one selection line](verification-report-format.md) in
   the same Evidence section. Use the report's UTC date. High-risk reports
   also bind the request's abuse assessment with
   `Abuse Class Assessment: bound-to-request`. A FAIL remains visible until
   superseded.

A new version in an eligible family needs no configuration edit. The
validator checks the declaration and the review chain. The reviewer checks
the live catalog and the session. Preserve earlier verdicts.

Review changes to these rules with the previously trusted validator and
its eligible reviewer. From that checkout run `bin/pipeline review accept`
with `--repo-root <candidate-checkout>`. Record any transition mismatch.
A candidate cannot authorize itself.

A verdict grants no push, merge, release, spend, destructive or live-data authority.
