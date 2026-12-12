# Verification report body

```text
Event type: verification-report
VERDICT: GO | NITS | FAIL
Verification request: coordination/mailbox/sent/<request>.md@<full-commit>
Reviewer model: <current admitted model>
Abuse Class Assessment: bound-to-request  # high-risk only
Supersedes: coordination/mailbox/sent/<report>.md@<full-commit>  # optional

## Findings

<concise findings>

## Evidence

$ <executed command>
→ <observed result>

## Finding Refs  # optional; bullets only

- <path>@<full 40-hex commit that contains it>
```

Header fields are read only above the first `##` heading. `bin/pipeline review
accept` writes this body and its envelope for you, then commits it and checks
the committed bytes. A hand-written body (for example one with Finding Refs)
goes to `bin/pipeline mail send <reviewer> <author> verification-report
<subject>` on stdin at the request commit: it adds the envelope and
runs the same checks, but only stages the file, so commit that path alone and
check that `git show HEAD:<path>` matches the file byte for byte. `review
validate --candidate` takes a complete artifact inside the repository,
envelope included, never a bare body.
