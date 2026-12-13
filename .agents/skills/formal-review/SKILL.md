---
name: formal-review
description: Use only for an independent GO, NITS, or FAIL review of one exact committed range.
---

# Formal review

Use focused checks for routine work. Follow the [risk classes](../../../docs/protocol/agents/risk-classes.md)
for changes requiring a verdict.

**Assign once.** A direct operator assignment to review a PR covers fixes
to the same issue in that PR until closure. A commit change alone needs no
new assignment. Respect any narrower limits. Stop for a scope change,
an expired or withdrawn assignment, or loss of independence. Mail cannot
assign the reviewer. Never extend a previous grant retroactively.

**One independent reviewer.** Check the exact committed request and diff.
Reproduce the relevant evidence. On a correction, verify the open findings,
the delta and affected behavior. Repeat wider checks only when the change
warrants them. Use a helper only for a distinct unresolved question. For
high-risk controls use a different model family and assess each abuse class.

**One record.** Use the best available frontier model for the task. Check
the provider catalog, account access, actual session ID and effort. Leave
the decision open if the choice cannot be verified. Use `review accept`
with [findings and evidence](verification-report-format.md). Each verdict
binds one exact request. Fixes need a fresh request and explicit
`Supersedes` to close a FAIL. Preserve the original commits.

Changes to this policy require the previously trusted validator and an
eligible reviewer. Use `--repo-root <candidate-checkout>` from the trusted
checkout. Review grants no merge, deployment or other external effect.
