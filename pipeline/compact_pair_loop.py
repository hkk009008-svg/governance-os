#!/usr/bin/env python3
"""Compose and validate the repository's exact-range review pair."""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import codex_protocol_model
import git_runner
import safe_io
import protocol_mailbox


_request_reads: ContextVar[dict | None] = ContextVar("request_reads", default=None)


@contextmanager
def request_read_scope():
    """Reuse validated immutable requests only within one gate/status invocation.

    No HEAD, worktree bytes, failed validation, or report verdict is cached.
    The root is part of each key; a later invocation starts with no saved reads.
    """
    token = _request_reads.set({})
    try:
        yield
    finally:
        _request_reads.reset(token)


SHA_RE = re.compile(r"[0-9a-f]{40}")
_MEMBER = "|".join(protocol_mailbox.APP_MEMBERS)
REQUEST_RE = re.compile(
    r"coordination/mailbox/sent/"
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z-"
    rf"(?P<author>{_MEMBER})-to-(?P<reviewer>{_MEMBER})-"
    r"verify-request\.md"
)
REPORT_RE = re.compile(
    r"coordination/mailbox/sent/"
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z-"
    rf"(?P<reviewer>{_MEMBER})-to-(?P<recipient>{_MEMBER}|all)-"
    r"verification-report\.md"
)
MAX_EVENT_BYTES = protocol_mailbox.MAX_EVENT_BYTES
# Finding refs written now must name a full object ID (SHA-1 or SHA-256).
_FINDING_REF_COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
MATERIAL_BEHAVIOR_RISK = "material-behavior"
HIGH_RISK_CONTROL = "high-risk-control"
ABUSE_ASSESSMENT_BOUND_TO_REQUEST = "bound-to-request"
ADMITTING_VERDICTS = frozenset({"GO", "NITS"})
VALID_VERDICTS = ADMITTING_VERDICTS | {"FAIL"}


class CompactPairError(ValueError):
    pass


@dataclass(frozen=True)
class VerifyRequest:
    path: str
    trigger_commit: str
    reviewed_head: str
    reviewed_base: str
    author_member: str
    author_model: str
    reviewer_member: str
    risk_class: str
    abuse_class_assessment: tuple[str, ...]
    outcome: str


@dataclass(frozen=True)
class VerificationReport:
    path: str
    verdict: str
    request_path: str
    request_commit: str
    reviewer_member: str
    reviewer_model: str
    findings: str
    evidence: tuple[str, ...]
    supersedes: tuple[str, str] | None
    abuse_class_assessment_binding: str | None


def _repo_path(root: Path, value: str | os.PathLike[str]) -> str:
    root = root.resolve()
    path = Path(value)
    if path.is_absolute():
        try:
            value = path.relative_to(root).as_posix()
        except ValueError as exc:
            raise CompactPairError("artifact path is outside the repository") from exc
    else:
        value = path.as_posix()
    pure = PurePosixPath(value)
    if (
        not value
        or pure.is_absolute()
        or pure.as_posix() != value
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise CompactPairError("artifact path is not canonical repository-relative")
    return value


def _git(root: Path, *arguments: str) -> bytes:
    result = git_runner.run_git(root, arguments, mode="authority")
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise CompactPairError(detail or f"git {arguments[0]} failed")
    return result.stdout


def _full_commit(root: Path, value: str, label: str) -> str:
    if SHA_RE.fullmatch(value) is None:
        raise CompactPairError(f"{label} must be one full lowercase commit SHA")
    resolved = _git(root, "rev-parse", "--verify", f"{value}^{{commit}}").decode().strip()
    if resolved != value:
        raise CompactPairError(f"{label} commit does not resolve exactly")
    return value


def _resolve_rev(root: Path, value: str, label: str) -> str:
    if not value or value != value.strip() or value.startswith("-"):
        raise CompactPairError(f"{label} must be one Git revision")
    resolved = _git(root, "rev-parse", "--verify", f"{value}^{{commit}}").decode().strip()
    if SHA_RE.fullmatch(resolved) is None:
        raise CompactPairError(f"{label} did not resolve to one commit")
    return resolved


def _resolve_range(root: Path, base: str, head: str) -> tuple[str, str]:
    first = (_resolve_rev(root, base, "Reviewed base"), _resolve_rev(root, head, "Reviewed head"))
    second = (_resolve_rev(root, base, "Reviewed base"), _resolve_rev(root, head, "Reviewed head"))
    if first != second:
        raise CompactPairError("Reviewed range moved while composing; use explicit SHAs")
    return first


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    result = git_runner.run_git(
        root, ("merge-base", "--is-ancestor", ancestor, descendant), mode="authority"
    )
    if result.returncode not in {0, 1}:
        raise CompactPairError("Git ancestry check failed")
    return result.returncode == 0


def _read_regular(root: Path, path: str) -> bytes:
    """Exact bytes of one bounded regular artifact, refusing links on every platform.

    ``safe_io`` opens with ``O_BINARY`` so the size and bytes compared are the
    committed ones (no CRLF translation on Windows) and with ``O_NOFOLLOW``;
    it refuses a linked parent or a Windows reparse point and requires the
    file to keep its identity and size while it is read.
    """

    try:
        return safe_io.read_regular_bytes(root, path, max_bytes=MAX_EVENT_BYTES)
    except safe_io.SafeIOError as exc:
        raise CompactPairError(str(exc)) from exc


def _decode(raw: bytes, label: str) -> str:
    if len(raw) > MAX_EVENT_BYTES or b"\x00" in raw:
        raise CompactPairError(f"{label} is not one bounded text artifact")
    try:
        return raw.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        raise CompactPairError(f"{label} is not UTF-8") from exc


def _artifact_blocks(raw: bytes, path: str, label: str) -> tuple[str, list[str], list[str]]:
    """Return the text, the header field lines, and the section lines.

    The envelope must match the filename, and lines break at LF only (see
    ``protocol_mailbox.event_lines``). Header fields are the lines between
    the four envelope lines and the first ``## `` heading; a ``Label: `` line
    inside Outcome, Findings or Evidence is quoted text, never a binding.
    """

    text = _decode(raw, label)
    try:
        protocol_mailbox.validate_event_envelope_bytes(
            raw, path, kinds=protocol_mailbox.FORMAL_REVIEW_KINDS
        )
        lines = protocol_mailbox.event_lines(text)
    except protocol_mailbox.EnvelopeError as exc:
        raise CompactPairError(f"{label} {exc}") from exc
    sections = next(
        (index for index in range(4, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    return text, lines[4:sections], lines[sections:]


def _field(lines: list[str], label: str, *, optional: bool = False) -> str | None:
    prefix = f"{label}: "
    matches = [line[len(prefix) :] for line in lines if line.startswith(prefix)]
    if not matches and optional:
        return None
    if len(matches) != 1 or not matches[0] or matches[0] != matches[0].strip():
        raise CompactPairError(f"missing, duplicate, or invalid {label}")
    return matches[0]


def _section(lines: list[str], heading: str, *, optional: bool = False) -> list[str] | None:
    positions = [index for index, line in enumerate(lines) if line == heading]
    if not positions and optional:
        return None
    if len(positions) != 1:
        raise CompactPairError(f"missing or duplicate {heading}")
    start = positions[0] + 1
    end = next(
        (
            index
            for index in range(start, len(lines))
            if lines[index].startswith("## ")
            or lines[index].startswith("Cursor at send: ")
        ),
        len(lines),
    )
    return lines[start:end]


def _envelope_sender(text: str) -> str:
    matches = re.findall(r"\*\*From:\*\* ([a-z0-9]+)(?: \(online\))?(?:\r?\n|$)", text)
    if len(matches) != 1:
        raise CompactPairError("missing or duplicate envelope sender")
    return matches[0]


def _abuse_entries(lines: list[str], required: bool) -> tuple[str, ...]:
    body = _section(lines, "## Abuse Class Assessment", optional=not required)
    if body is None:
        return ()
    entries = tuple(line[2:].strip() for line in body if line.startswith("- "))
    if not entries or any(not entry for entry in entries) or len(entries) != len(set(entries)):
        raise CompactPairError("Abuse Class Assessment must contain unique nonempty bullets")
    if any(line.strip() and not line.startswith("- ") for line in body):
        raise CompactPairError("Abuse Class Assessment accepts only bullet entries")
    return entries


def _formal_profile(risk_class: str) -> codex_protocol_model.ReviewProfile:
    if risk_class not in {MATERIAL_BEHAVIOR_RISK, HIGH_RISK_CONTROL}:
        raise CompactPairError("formal review risk must be material-behavior or high-risk-control")
    return codex_protocol_model.review_profile_for(risk_class)


def _parse_request_bytes(root: Path, path: str, raw: bytes, trigger_commit: str) -> VerifyRequest:
    match = REQUEST_RE.fullmatch(path)
    if match is None:
        raise CompactPairError("verify-request path is not canonical")
    route_problem = protocol_mailbox.formal_review_route_problem(
        "verify-request", match.group("author"), match.group("reviewer")
    )
    if route_problem:
        raise CompactPairError(route_problem)
    text, header, sections = _artifact_blocks(raw, path, "verify-request")
    if _field(header, "Event type") != "verify-request":
        raise CompactPairError("Event type must be verify-request")
    if _envelope_sender(text) != match.group("author"):
        raise CompactPairError("request envelope sender does not match filename")
    base = str(_field(header, "Reviewed base"))
    head = str(_field(header, "Reviewed head"))
    if SHA_RE.fullmatch(base) is None or SHA_RE.fullmatch(head) is None:
        raise CompactPairError("Reviewed base/head must be full lowercase commit SHAs")
    risk_class = str(_field(header, "Risk class"))
    profile = _formal_profile(risk_class)
    outcome_lines = _section(sections, "## Outcome") or []
    outcome = "\n".join(outcome_lines).strip()
    if not outcome:
        raise CompactPairError("Outcome must be nonempty")
    return VerifyRequest(
        path=path,
        trigger_commit=trigger_commit,
        reviewed_base=base,
        reviewed_head=head,
        author_member=match.group("author"),
        author_model=str(_field(header, "Author model")),
        reviewer_member=match.group("reviewer"),
        risk_class=risk_class,
        abuse_class_assessment=_abuse_entries(
            sections, required=profile.requires_abuse_class_assessment
        ),
        outcome=outcome,
    )


def _author_admission_violations(request: VerifyRequest) -> list[str]:
    """The one time-dependent request rule: is the author model admitted today."""

    if codex_protocol_model.model_is_current_author(request.author_model):
        return []
    return ["Author model is not currently admitted"]


def validate_request_candidate(
    root: Path, request: VerifyRequest, *, current_admission: bool = True
) -> list[str]:
    """Rules for a parsed request; ``current_admission=False`` judges structure only.

    Structure (member/model family binding, abuse-class scope, an exact
    strict-ancestor range) never depends on time. Whether the author model is
    admitted today does, so a historical judgement leaves it out.
    """

    violations = _author_admission_violations(request) if current_admission else []
    if not codex_protocol_model.model_family_matches_member(
        request.author_model, request.author_member
    ):
        violations.append("author model family does not match author member")
    if request.risk_class != HIGH_RISK_CONTROL and request.abuse_class_assessment:
        violations.append("Abuse Class Assessment is only valid for high-risk-control")
    try:
        base = _full_commit(root, request.reviewed_base, "Reviewed base")
        head = _full_commit(root, request.reviewed_head, "Reviewed head")
        if base == head or not _is_ancestor(root, base, head):
            violations.append("Reviewed base must be a strict ancestor of Reviewed head")
    except CompactPairError as exc:
        violations.append(str(exc))
    return violations


def parse_verify_request_structure(
    root: Path, request_path: str | os.PathLike[str], trigger_commit: str
) -> VerifyRequest:
    root = root.resolve()
    path = _repo_path(root, request_path)
    trigger = _full_commit(root, trigger_commit, "request trigger")
    changed = _git(
        root,
        "diff-tree",
        "--root",
        "--no-commit-id",
        "--name-status",
        "-r",
        trigger,
        "--",
        path,
    ).decode("utf-8", "strict").splitlines()
    if changed != [f"A\t{path}"]:
        raise CompactPairError("verify-request must be added by its trigger commit")
    raw = _git(root, "cat-file", "blob", f"{trigger}:{path}")
    return _parse_request_bytes(root, path, raw, trigger)


def parse_verify_request(
    root: Path,
    request_path: str | os.PathLike[str],
    trigger_commit: str,
    *,
    current_admission: bool = True,
) -> VerifyRequest:
    """Parse and validate a committed request at its trigger commit.

    With ``current_admission=False`` the author model need not be admitted
    today; every structural and placement rule still applies. Only requests
    that passed structure and placement are cached, the admission mode is
    part of the cache key, and a cached read is handed to a caller that needs
    current admission only after the author model's admission is checked
    again.
    """

    root = root.resolve()
    key = (root, str(request_path), trigger_commit, current_admission)
    reads = _request_reads.get()
    if reads is not None and key in reads:
        cached = reads[key]
        admission = _author_admission_violations(cached) if current_admission else []
        if admission:
            raise CompactPairError("; ".join(admission))
        return cached
    request = parse_verify_request_structure(root, request_path, trigger_commit)
    violations = validate_request_candidate(
        root, request, current_admission=current_admission
    )
    parents = _git(root, "show", "-s", "--format=%P", request.trigger_commit).decode().split()
    changed = _git(
        root,
        "diff-tree",
        "--root",
        "--no-commit-id",
        "--name-only",
        "-r",
        request.trigger_commit,
    ).decode("utf-8", "strict").splitlines()
    if parents != [request.reviewed_head] or changed != [request.path]:
        violations.append(
            "verify-request must be the only change in a commit directly after Reviewed head"
        )
    if violations:
        raise CompactPairError("; ".join(violations))
    if reads is not None:
        reads[key] = request
    return request


def parse_verify_request_candidate(
    root: Path, candidate_path: str | os.PathLike[str], final_path: str | os.PathLike[str]
) -> VerifyRequest:
    root = root.resolve()
    candidate = _repo_path(root, candidate_path)
    final = _repo_path(root, final_path)
    return _parse_request_bytes(root, final, _read_regular(root, candidate), "")


def _object_exists(root: Path, commit: str, path: str) -> bool:
    """Whether `<commit>:<path>` names an object in *root*'s object store.

    `cat-file -e` answers by exit code and prints nothing, so no output is
    parsed. It reads the object store rather than any branch, which is what a
    finding reference needs: evidence committed on a branch invisible from the
    default one is still citable, and a fabricated commit is in no store at all.
    """
    result = git_runner.run_git(
        root, ("cat-file", "-e", f"{commit}:{path}"), mode="authority"
    )
    return result.returncode == 0


def _resolution_hint(root: Path, revision: str) -> str:
    if not revision:
        return ""
    try:
        resolved = _resolve_rev(root, revision, "finding ref")
    except CompactPairError:
        return ""
    return f". '{revision}' resolves to {resolved} now; cite that only if it is the commit you mean"


def _require_path_references_resolve(root: Path, references: Sequence[str]) -> None:
    """Refuse a new `path@commit` reference that is not an existing object at a full commit.

    Canonical shape was the only check, and shape is satisfied by any forty hex
    characters. Three references were composed in one session that were
    well-formed and wrong: two named commits that do not exist, invented while
    transcribing, and the shape check accepted both. A reference is the one part
    of a request a reader cannot verify by reading the request, so a fabricated
    one is worse than a missing one — it reads as provenance and resolves to
    nothing. For the same reason the commit must be a full lowercase object ID
    and must peel to a commit: `HEAD`, a branch name or an abbreviation means
    something else once history moves, and a tree ID is not a commit.

    Deliberately only for new writes (compose, the fixed writer, and `review
    validate`), never in the shared parser. Of 581 `path@commit` references
    across committed events, 23 no longer resolve because the history they
    named was rewritten. Those are frozen artifacts and re-judging them would
    turn coordination checks red for events nobody can now amend. New
    references are the ones an author can still get right.

    An entry without `@` (a bare `sha256:` digest or a note) is not checked,
    because nothing here holds the bytes it names. That is a real gap and the
    reason it stays a gap is worth stating: the third bad reference of that
    session was a digest naming the wrong document, and this guard would not
    have caught it.
    """
    for reference in references:
        if "@" not in reference:
            continue
        path, _, commit = reference.rpartition("@")
        if (
            not path
            or path.startswith("sha256:")
            or _FINDING_REF_COMMIT_RE.fullmatch(commit) is None
        ):
            raise CompactPairError(
                f"finding ref must be path@<full lowercase commit ID>: {reference}"
                + _resolution_hint(root, commit)
            )
        if _object_exists(root, f"{commit}^{{commit}}", path):
            continue
        raise CompactPairError(
            f"finding ref names an object that does not exist: {reference}. "
            "A reference is the part of a request a reader cannot check by "
            "reading it, so a well-formed one that resolves to nothing reads as "
            "provenance and is not. Verify the commit and path before citing them."
        )


def _finding_ref_entries(sections: list[str]) -> tuple[str, ...] | None:
    """The `## Finding Refs` bullets of a new artifact, or None without the section."""

    body = _section(sections, "## Finding Refs", optional=True)
    if body is None:
        return None
    if any(line.strip() and not line.startswith("- ") for line in body):
        raise CompactPairError("Finding Refs accepts only bullet entries")
    entries = tuple(line[2:].strip() for line in body if line.startswith("- "))
    if any(not entry for entry in entries):
        raise CompactPairError("Finding Refs bullets must be nonempty")
    return entries


_SELF_CHECK_STAMP = "0000-00-00T00-00-00Z"


def _parse_composed_request(
    root: Path, body: str, author_member: str, reviewer_member: str
) -> tuple[VerifyRequest, tuple[str, ...]]:
    """Parse a composed body inside the envelope the fixed writer will add."""

    path = (
        f"coordination/mailbox/sent/{_SELF_CHECK_STAMP}-"
        f"{author_member}-to-{reviewer_member}-verify-request.md"
    )
    raw = protocol_mailbox.event_bytes(
        _SELF_CHECK_STAMP, author_member, reviewer_member, "compose self-check", body
    )
    try:
        request = _parse_request_bytes(root, path, raw, "")
        _text, _header, sections = _artifact_blocks(raw, path, "verify-request")
        references = _finding_ref_entries(sections) or ()
    except CompactPairError as exc:
        raise CompactPairError(f"composed request does not parse back: {exc}") from exc
    return request, references


def compose_request(
    root: Path,
    *,
    author_member: str,
    author_model: str,
    reviewer_member: str,
    risk_class: str,
    base_rev: str,
    head_rev: str,
    outcome: str,
    abuse_assessments: Sequence[str] = (),
    finding_refs: Sequence[str] = (),
) -> str:
    root = root.resolve()
    problem = protocol_mailbox.formal_review_route_problem(
        "verify-request", author_member, reviewer_member
    )
    if problem:
        raise CompactPairError(problem)
    profile = _formal_profile(risk_class)
    if not codex_protocol_model.model_is_current_author(author_model):
        raise CompactPairError("Author model is not currently admitted")
    if not codex_protocol_model.model_family_matches_member(author_model, author_member):
        raise CompactPairError("author model family does not match author member")
    base, head = _resolve_range(root, base_rev, head_rev)
    if base == head or not _is_ancestor(root, base, head):
        raise CompactPairError("Reviewed base must be a strict ancestor of Reviewed head")
    outcome = outcome.strip()
    if not outcome:
        raise CompactPairError("Outcome must be nonempty")
    assessments = tuple(item.strip() for item in abuse_assessments if item.strip())
    if profile.requires_abuse_class_assessment and not assessments:
        raise CompactPairError("high-risk-control requires an Abuse Class Assessment")
    if not profile.requires_abuse_class_assessment and assessments:
        raise CompactPairError("Abuse Class Assessment is only valid for high-risk-control")
    if len(assessments) != len(set(assessments)):
        raise CompactPairError("Abuse Class Assessment entries must be unique")
    references = tuple(item.strip() for item in finding_refs if item.strip())
    if len(references) != len(set(references)):
        raise CompactPairError("finding refs must be unique")
    if any("\n" in item or "\r" in item for item in (*assessments, *references)):
        raise CompactPairError("Abuse Class Assessment and finding ref entries must be one line each")
    _require_path_references_resolve(root, references)
    lines = [
        "Event type: verify-request",
        f"Reviewed base: {base}",
        f"Reviewed head: {head}",
        f"Author model: {author_model}",
        f"Risk class: {risk_class}",
        "",
        "## Outcome",
        "",
        outcome,
    ]
    if assessments:
        lines += ["", "## Abuse Class Assessment", ""]
        lines += [f"- {item}" for item in assessments]
    if references:
        lines += ["", "## Finding Refs", ""]
        lines += [f"- {item}" for item in references]
    body = "\n".join(lines)
    # Refuse here what the writer and the gate would refuse later, and an
    # Outcome that opens a list section the checks above never saw.
    parsed, parsed_references = _parse_composed_request(
        root, body, author_member, reviewer_member
    )
    if parsed.abuse_class_assessment != assessments or parsed_references != references:
        raise CompactPairError(
            "composed request does not parse back: the Outcome must not open an "
            "Abuse Class Assessment or Finding Refs section"
        )
    return body


def _artifact_reference(
    value: str, pattern: re.Pattern[str], label: str, noun: str
) -> tuple[str, str]:
    """Split a `path@commit` binding exactly as the artifact bytes spell it.

    No path normalisation: an absolute, backslash, dotted or otherwise
    non-canonical spelling is refused on every platform, so the same
    committed bytes bind the same artifact in every checkout.
    """

    path, separator, commit = value.rpartition("@")
    if not separator or pattern.fullmatch(path) is None or SHA_RE.fullmatch(commit) is None:
        raise CompactPairError(f"{label} must bind a canonical {noun}@commit")
    return path, commit


def _parse_report_bytes(root: Path, path: str, raw: bytes) -> VerificationReport:
    match = REPORT_RE.fullmatch(path)
    if match is None:
        raise CompactPairError("verification-report path is not canonical")
    problem = protocol_mailbox.formal_review_route_problem(
        "verification-report", match.group("reviewer"), match.group("recipient")
    )
    if problem:
        raise CompactPairError(problem)
    text, header, sections = _artifact_blocks(raw, path, "verification-report")
    if _field(header, "Event type") != "verification-report":
        raise CompactPairError("Event type must be verification-report")
    if _envelope_sender(text) != match.group("reviewer"):
        raise CompactPairError("report envelope sender does not match filename")
    verdict = str(_field(header, "VERDICT"))
    if verdict not in VALID_VERDICTS:
        raise CompactPairError("VERDICT must be GO, NITS, or FAIL")
    request_path, request_commit = _artifact_reference(
        str(_field(header, "Verification request")),
        REQUEST_RE,
        "Verification request",
        "request",
    )
    supersedes_value = _field(header, "Supersedes", optional=True)
    supersedes = (
        _artifact_reference(str(supersedes_value), REPORT_RE, "Supersedes", "report")
        if supersedes_value is not None
        else None
    )
    findings = "\n".join(_section(sections, "## Findings") or []).strip()
    if not findings:
        raise CompactPairError("Findings must be nonempty")
    evidence = tuple(
        line for line in (_section(sections, "## Evidence", optional=True) or []) if line.strip()
    )
    return VerificationReport(
        path=path,
        verdict=verdict,
        request_path=request_path,
        request_commit=request_commit,
        reviewer_member=match.group("reviewer"),
        reviewer_model=str(_field(header, "Reviewer model")),
        findings=findings,
        evidence=evidence,
        supersedes=supersedes,
        abuse_class_assessment_binding=_field(
            header, "Abuse Class Assessment", optional=True
        ),
    )


def parse_verification_report(
    root: Path, report_path: str | os.PathLike[str]
) -> VerificationReport:
    root = root.resolve()
    path = _repo_path(root, report_path)
    return _parse_report_bytes(root, path, _read_regular(root, path))


def parse_verification_report_committed_bytes(
    root: Path,
    report_path: str | os.PathLike[str],
    raw: bytes,
) -> VerificationReport:
    root = root.resolve()
    return _parse_report_bytes(root, _repo_path(root, report_path), raw)


def parse_verification_report_candidate(
    root: Path, candidate_path: str | os.PathLike[str], final_path: str | os.PathLike[str]
) -> VerificationReport:
    root = root.resolve()
    candidate = _repo_path(root, candidate_path)
    final = _repo_path(root, final_path)
    return _parse_report_bytes(root, final, _read_regular(root, candidate))


def request_for_report(
    root: Path, report: VerificationReport, *, current_admission: bool = True
) -> VerifyRequest:
    return parse_verify_request(
        root,
        report.request_path,
        report.request_commit,
        current_admission=current_admission,
    )


def _basic_report_violations(
    report: VerificationReport,
    request: VerifyRequest,
    *,
    current_admission: bool = True,
) -> list[str]:
    violations: list[str] = []
    request_match = REQUEST_RE.fullmatch(request.path)
    report_match = REPORT_RE.fullmatch(report.path)
    if request_match is None or report_match is None:
        return ["request or report path is not canonical"]
    if report.reviewer_member != request.reviewer_member:
        violations.append("report publisher is not the requested reviewer")
    if report_match.group("recipient") not in {request.author_member, "all"}:
        violations.append("report recipient does not match request author")
    if current_admission:
        if not codex_protocol_model.reviewer_id_is_eligible(report.reviewer_model):
            violations.append("Use an eligible exact frontier ID from the running reviewer session")
        elif report.verdict in ADMITTING_VERDICTS:
            problem = codex_protocol_model.selection_problem(
                report.reviewer_model, Path(report.path).name[:10], report.evidence
            )
            if problem:
                violations.append(problem)
    elif not codex_protocol_model.model_is_historical_reviewer(report.reviewer_model):
        violations.append("Reviewer model has no review history in policy")
    if not codex_protocol_model.model_family_matches_member(
        report.reviewer_model, report.reviewer_member
    ):
        violations.append("reviewer model family does not match reviewer member")
    profile = codex_protocol_model.review_profile_for(request.risk_class)
    if profile.requires_different_model and not codex_protocol_model.models_are_independent(
        request.author_model, report.reviewer_model
    ):
        violations.append("author and reviewer must use different admitted model families")
    if profile.requires_abuse_class_assessment:
        if not request.abuse_class_assessment:
            violations.append("high-risk-control request lacks Abuse Class Assessment")
        if report.abuse_class_assessment_binding != ABUSE_ASSESSMENT_BOUND_TO_REQUEST:
            violations.append("high-risk-control report must bind Abuse Class Assessment")
    elif report.abuse_class_assessment_binding is not None:
        violations.append("Abuse Class Assessment binding is only valid for high-risk-control")
    if report.verdict in ADMITTING_VERDICTS and (
        not any(line.startswith("$ ") and line[2:].strip() for line in report.evidence)
        or not any(line.startswith("→ ") and line[2:].strip() for line in report.evidence)
    ):
        violations.append("admitting verdict requires command and output evidence")
    return violations


def _load_report_at_introduction(
    root: Path, path: str, commit: str, history_head: str
) -> tuple[VerificationReport, VerifyRequest]:
    commit = _full_commit(root, commit, "report introduction")
    if not _is_ancestor(root, commit, history_head):
        raise CompactPairError("superseded report is not in candidate history")
    changed = _git(
        root,
        "diff-tree",
        "--root",
        "--no-commit-id",
        "--name-status",
        "-r",
        commit,
        "--",
        path,
    ).decode("utf-8", "strict").splitlines()
    if changed != [f"A\t{path}"]:
        raise CompactPairError("Supersedes must name the report introduction commit")
    report = _parse_report_bytes(root, path, _git(root, "cat-file", "blob", f"{commit}:{path}"))
    # The superseded verdict is history: judge its structure, not whether its
    # models are admitted today, or retiring a model would freeze a FAIL that
    # a currently admitted remediation report should retire.
    request = request_for_report(root, report, current_admission=False)
    basic = _basic_report_violations(report, request, current_admission=False)
    if basic:
        raise CompactPairError("superseded report is invalid: " + "; ".join(basic))
    return report, request


def _supersedes_violations(
    root: Path,
    report: VerificationReport,
    request: VerifyRequest,
    history_head: str,
) -> list[str]:
    if report.supersedes is None:
        return []
    path, commit = report.supersedes
    if path == report.path:
        return ["Supersedes cannot name the report itself"]
    try:
        previous, previous_request = _load_report_at_introduction(
            root, path, commit, history_head
        )
    except CompactPairError as exc:
        return [f"Supersedes binding invalid: {exc}"]
    violations: list[str] = []
    if previous.reviewer_member != report.reviewer_member:
        violations.append("a reviewer supersedes only its own report")
    same_request = (
        previous.request_path == report.request_path
        and previous.request_commit == report.request_commit
    )
    if not same_request:
        if previous.verdict != "FAIL":
            violations.append("a different-request supersession must replace a FAIL")
        if request.risk_class != previous_request.risk_class:
            violations.append("remediation risk class changed")
        if request.reviewed_base != previous_request.reviewed_head:
            violations.append("remediation base must equal the failed reviewed head")
    return violations


def validate_report(
    root: Path,
    report: VerificationReport,
    *,
    history_head: str = "HEAD",
    current_admission: bool = True,
) -> list[str]:
    """Report and request rules; ``current_admission=False`` judges structure only.

    Use the default to decide whether a verdict may admit now: the reviewer
    ID must be eligible and an admitting verdict must carry its Frontier
    selection evidence. Use False to decide whether a published verdict
    exists at all (a FAIL keeps blocking, and stays supersedable, after its
    models are retired): every structural binding, a reviewer ID with review
    history in policy, and an independent registered model pair are still
    required.
    """

    root = root.resolve()
    try:
        request = request_for_report(root, report, current_admission=current_admission)
        resolved_history = _git(root, "rev-parse", f"{history_head}^{{commit}}").decode().strip()
        if not _is_ancestor(root, request.trigger_commit, resolved_history):
            raise CompactPairError("request commit is not in candidate history")
    except CompactPairError as exc:
        return [f"request binding invalid: {exc}"]
    return _basic_report_violations(
        report, request, current_admission=current_admission
    ) + _supersedes_violations(root, report, request, resolved_history)


def validate_published_report(
    root: Path,
    report: VerificationReport,
    report_commit: str,
    *,
    history_head: str = "HEAD",
    current_admission: bool = True,
) -> list[str]:
    """Validate the report and require its commit to contain only that report."""

    violations = validate_report(
        root, report, history_head=history_head, current_admission=current_admission
    )
    try:
        commit = _full_commit(root.resolve(), report_commit, "report introduction")
        parents = _git(root, "show", "-s", "--format=%P", commit).decode().split()
        changed = _git(
            root,
            "diff-tree",
            "--root",
            "--no-commit-id",
            "--name-status",
            "-r",
            commit,
        ).decode("utf-8", "strict").splitlines()
        if parents != [report.request_commit] or changed != [f"A\t{report.path}"]:
            violations.append(
                "verification-report must be the only change in a commit directly after its request"
            )
    except CompactPairError as exc:
        violations.append(str(exc))
    return violations


def new_artifact_violations(root: Path, relative: str, raw: bytes) -> list[str]:
    """Every rule a formal-review artifact must meet before it is written.

    This is the one pre-publish judgement shared by the fixed writer
    (``bin/pipeline mail send``) and ``bin/pipeline review validate``. On top
    of what the gate checks once the artifact is committed, it requires what
    only a new write can still get right: HEAD must be the commit the
    artifact's own commit has to follow (the Reviewed head for a request, the
    request commit for a report), and every `path@commit` finding ref must
    name an existing object at a full commit ID. None of this is applied to
    committed artifacts. Raises CompactPairError when the bytes do not parse.
    """

    root = root.resolve()
    try:
        match = protocol_mailbox.validate_event_envelope_bytes(
            raw, relative, kinds=protocol_mailbox.load_known_kinds(root)
        )
    except protocol_mailbox.EnvelopeError as exc:
        raise CompactPairError(str(exc)) from exc
    problem = protocol_mailbox.new_write_envelope_problem(
        match.group("kind"), match.group("sender"), match.group("recipient")
    )
    if problem:
        raise CompactPairError(problem)
    head = _resolve_rev(root, "HEAD", "HEAD")
    if match.group("kind") == "verify-request":
        request = _parse_request_bytes(root, relative, raw, "")
        violations = validate_request_candidate(root, request)
        if head != request.reviewed_head:
            violations.append(
                "HEAD must be the Reviewed head so the request commit follows it directly"
            )
    else:
        report = _parse_report_bytes(root, relative, raw)
        violations = validate_report(root, report)
        if head != report.request_commit:
            violations.append(
                "HEAD must be the request commit so the report commit follows it directly"
            )
    _text, _header, sections = _artifact_blocks(raw, relative, match.group("kind"))
    try:
        _require_path_references_resolve(root, _finding_ref_entries(sections) or ())
    except CompactPairError as exc:
        violations.append(str(exc))
    return violations


def _validate_candidate(
    root: Path, candidate: str, final_relative: str
) -> list[str]:
    root = root.resolve()
    raw = _read_regular(root, _repo_path(root, candidate))
    return new_artifact_violations(root, _repo_path(root, final_relative), raw)


def _main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    """Run one subcommand; *prog* is the name bin/pipeline gave it, for usage text."""

    parser = argparse.ArgumentParser(prog="compact_pair_loop.py")
    commands = parser.add_subparsers(dest="command", required=True)
    named = {"prog": prog} if prog else {}
    candidate = commands.add_parser("validate-candidate", **named)
    candidate.add_argument("--repo-root", required=True, type=Path)
    candidate.add_argument("--candidate", required=True)
    candidate.add_argument("--final-relative", required=True)
    compose = commands.add_parser(
        "compose-request",
        description="Compose a verify-request; required Outcome text is read from stdin.",
        **named,
    )
    compose.add_argument("--repo-root", required=True, type=Path)
    compose.add_argument("--author", required=True)
    compose.add_argument("--author-model", required=True)
    compose.add_argument("--reviewer", required=True)
    compose.add_argument("--risk-class", required=True)
    compose.add_argument("--base", required=True)
    compose.add_argument("--head", default="HEAD")
    compose.add_argument("--abuse-class", action="append", default=[])
    compose.add_argument("--finding-ref", action="append", default=[])
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "compose-request":
            body = compose_request(
                arguments.repo_root,
                author_member=arguments.author,
                author_model=arguments.author_model,
                reviewer_member=arguments.reviewer,
                risk_class=arguments.risk_class,
                base_rev=arguments.base,
                head_rev=arguments.head,
                outcome=sys.stdin.read().lstrip("\ufeff"),  # see cli._prefer_utf8
                abuse_assessments=arguments.abuse_class,
                finding_refs=arguments.finding_ref,
            )
            print(body)
            return 0
        violations = _validate_candidate(
            arguments.repo_root, arguments.candidate, arguments.final_relative
        )
        if violations:
            raise CompactPairError("; ".join(violations))
    except (CompactPairError, OSError, UnicodeError) as exc:
        print(f"formal review validation failed: {exc}", file=sys.stderr)
        return 1
    print("formal review validation passed")
    return 0


def review_validate_main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    return _main(["validate-candidate", *arguments], prog="bin/pipeline review validate")


def review_request_main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    return _main(["compose-request", *arguments], prog="bin/pipeline review request")


if __name__ == "__main__":
    sys.exit(_main())
