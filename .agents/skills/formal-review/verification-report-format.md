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

## Finding Refs  # optional; bullets only

- <path>@<full 40-hex commit that contains it>
```

For GO and NITS, the reviewer writes the Frontier line once in Evidence
after checking the catalog and session. Use the exact [OpenAI](https://developers.openai.com/api/docs/models),
[Claude](https://platform.claude.com/docs/en/models/overview) or
[Gemini](https://aistudio.google.com/docs/models) link
for the corresponding family. Use the UTC day of publication. A FAIL can
be reported without this line.

Header fields are read only above the first `##` heading. `bin/pipeline review
accept` writes this body and its envelope for you, then commits it and checks
the committed bytes. A hand-written body (for example one with Finding Refs)
goes to `bin/pipeline mail send <reviewer> <author> verification-report
<subject>` on stdin at the request commit: it adds the envelope and
runs the same checks, but only stages the file, so commit that path alone and
check that `git show HEAD:<path>` matches the file byte for byte. `review
validate --candidate` takes a complete artifact inside the repository,
envelope included, never a bare body.
