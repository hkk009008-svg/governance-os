# Verification report body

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

For GO and NITS, the reviewer writes the Frontier line once in Evidence
after checking the catalog and session. Use the exact [OpenAI](https://developers.openai.com/api/docs/models),
[Claude](https://platform.claude.com/docs/en/models/overview) or
[Gemini](https://ai.google.dev/gemini-api/docs/models) link
for the corresponding family. Use the UTC day of publication. A FAIL can
be reported without this line.
