# Review input

Use `bin/pipeline review accept --reviewer <member> --reviewer-model <actual-id> --verdict GO`
on the request commit. Supply one input on stdin or in `--findings-file`.

```text
<what you verified and any findings>
## Evidence
Frontier: <actual effort> | <why this model for the task>
$ <executed command>
→ <observed result>
```

For GO or NITS check the [OpenAI](https://developers.openai.com/api/docs/models)
or [Claude](https://platform.claude.com/docs/en/models/overview) catalog and
the running session. The CLI fills in the UTC date, declared ID and catalog.
Use the actual lowercase effort setting and a reason containing at least
one letter. Keep each field on one line without pipe characters. An
explicit full line uses the same exact ID, UTC day and catalog link.
A separate evidence file still works. A FAIL
requires findings and can omit the selection line.

## Committed report

```text
Event type: verification-report
VERDICT: GO | NITS | FAIL
Verification request: coordination/mailbox/sent/<request>.md@<full-commit>
Reviewer model: <exact running model ID>
Abuse Class Assessment: bound-to-request  # high-risk only
Supersedes: coordination/mailbox/sent/<report>.md@<full-commit>  # optional

## Findings

<concise findings>

## Evidence

Frontier: <UTC YYYY-MM-DD> | <same model ID> | <catalog URL> | <effort> | <why this model for the task>
$ <executed command>
→ <observed result>
```
