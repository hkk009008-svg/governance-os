#!/usr/bin/env python3
"""ci_admission_gate.py — risk-aware admission for authority-surface ranges.

The repository classifies review depth by risk (`review_profile_for`), binds
formal review to committed Compact Pair artifacts (`compact_pair_loop`), and
already validates those artifacts in smoke. What no gate did was connect the
two at the integration boundary: a pull request that rewrites an authority
surface (fixed writers, app adapters, dispatchers, CI itself) could merge with no
committed review at all. This gate closes exactly that gap and nothing more:

  1. Resolve the admitted range (default: merge-base with origin/main .. HEAD,
     falling back to local main when no remote-tracking main exists).
  2. List the commits in that range that touch an authority surface.
  3. Reject changes to already-published formal artifacts, even in mailbox-only
     ranges. Requests and reports are append-only; supersession retains originals.
     Otherwise, if there are no authority changes, ordinary and material work keeps its
     existing proportionate verification; this gate adds no ceremony to it.
  4. Otherwise require every such commit to be covered by a committed,
     structurally valid verification-report at HEAD whose verdict is GO or
     NITS and whose bound request declares `high-risk-control`. Validation is
     delegated to the canonical `compact_pair_loop.validate_report`, which
     validates the report's declared non-author seat and model-family fields.
     A two-parent merge inherits that report only when it is a byte-clean
     landing of exactly Reviewed head -> request -> report onto an integration
     parent already contained by Reviewed head.
     A current FAIL blocks until superseded; valid remediation carries the
     failed report's reviewed range forward instead of orphaning it.
     Whether a report exists and blocks is judged by structure alone, so
     retiring its model from config/model-families.toml cannot erase a FAIL;
     only a GO or NITS must also pass today's model admission. A canonical
     report in the range that is not structurally valid blocks: its verdict
     cannot be read, so it is never guessed.
     Repository bytes cannot attest which provider actually executed a review;
     protected external review identity/rules remain a separate requirement.

The gate reports capability facts about committed evidence. It grants no
authority, publishes nothing, and never mutates the repository.

Exit codes: 0 admitted; 1 blocked; 2 usage/environment error.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
# Only pipeline/ goes on sys.path: with the checkout root there, a root-level
# module named like a pipeline/ or standard-library module would replace it.
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import compact_pair_loop as pair  # noqa: E402
import git_runner  # noqa: E402
import protocol_mailbox  # noqa: E402

# Authority surfaces: executable authority, side-effect gating, trust-granting
# composition, instructions that members execute, and the integration gate
# itself. Directory entries end with a slash and match by prefix; file entries
# match whole paths; `:(glob)` entries are Git glob pathspecs. Every entry
# matches case-insensitively (see `_surface_pathspecs`), because Windows and
# macOS checkouts resolve a case variant onto the protected file. Extending
# this list is itself an authority-surface change, so the extension gets
# reviewed. Reference documents (README, ARCHITECTURE,
# OPERATIONS) describe the harness rather than instruct it and keep
# proportionate review instead.
AUTHORITY_SURFACES: tuple[str, ...] = (
    ".agents/plugins/",
    ".agents/skills/",
    ".claude/agents/",
    ".claude/settings.json",
    ".claude/skills/",
    ".codex/agents/",
    ".codex/config.toml",
    ".mcp.json",
    ".github/workflows/",
    "config/",
    "AGENTS.md",
    "bin/pipeline",
    "CLAUDE.md",
    "coordination/mailbox/kinds.txt",
    "docs/protocol/",
    "requirements-dev.txt",
    "pipeline/",
    # Attributes decide which bytes a reviewed blob checks out as (eol, text,
    # ident, working-tree-encoding), formal-artifact bytes included.
    ":(glob)**/.gitattributes",
    # pytest configuration and plugins. Discovery starts at each command-line
    # path and walks upward, so a nested file outranks the root configuration.
    ":(glob)**/conftest.py",
    ":(glob)**/pyproject.toml",
    ":(glob)**/pytest.ini",
    ":(glob)**/.pytest.ini",
    ":(glob)**/pytest.toml",
    ":(glob)**/.pytest.toml",
    ":(glob)**/setup.cfg",
    ":(glob)**/tox.ini",
    # Root-level import hijack points (pytest.py, sitecustomize.py, a module
    # named after a pipeline/ or standard-library module, ...). Wherever the
    # checkout root is on sys.path, a module, compiled module, extension, path
    # file, or regular package there shadows the real one. In a glob pathspec
    # `*` does not cross "/", so these match the root only.
    ":(glob)*.py",
    ":(glob)*.pyw",
    ":(glob)*.pyc",
    ":(glob)*.pyo",
    ":(glob)*.pyd",
    ":(glob)*.so",
    ":(glob)*.pth",
    ":(glob)*/__init__.*",
    "_pytest/",
    # Root-level programs. Windows resolves a bare command name in the current
    # directory before PATH: CreateProcess tries .exe there, and cmd.exe every
    # PATHEXT type. The desktop apps start the team adapter as `git` from the
    # checkout root, so every default PATHEXT type is a surface, and .cpl,
    # which some hosts add.
    ":(glob)*.exe",
    ":(glob)*.com",
    ":(glob)*.bat",
    ":(glob)*.cmd",
    ":(glob)*.vbs",
    ":(glob)*.vbe",
    ":(glob)*.js",
    ":(glob)*.jse",
    ":(glob)*.wsf",
    ":(glob)*.wsh",
    ":(glob)*.msc",
    ":(glob)*.cpl",
    # Load-bearing trust regressions and their shared fixture builders only;
    # ordinary UI, status, and app-readiness tests remain outside this boundary.
    "tests/unit/formal_review_support.py",
    "tests/unit/team_test_support.py",
    "tests/unit/test_check_coordination.py",
    "tests/unit/test_ci_admission_gate.py",
    "tests/unit/test_ci_supply_chain.py",
    "tests/unit/test_cli_dispatch.py",
    "tests/unit/test_codex_protocol_model.py",
    "tests/unit/test_compact_pair_loop.py",
    "tests/unit/test_git_runner.py",
    "tests/unit/test_governance_verify_all.py",
    "tests/unit/test_import_identity.py",
    "tests/unit/test_mailbox_writer.py",
    "tests/unit/test_model_families_config.py",
    "tests/unit/test_protocol_mailbox.py",
    "tests/unit/test_review_flow.py",
    "tests/unit/test_safe_io.py",
    "tests/unit/test_team_mcp.py",
    "tests/unit/test_team_messages.py",
    "tests/unit/test_team_security.py",
    "tests/unit/test_team_store_identity.py",
    "tests/unit/test_team_store_windows_sidecar.py",
    "tests/unit/test_team_test_support.py",
    "tests/unit/test_team_windows.py",
    "tests/unit/test_team_windows_app_container.py",
)

# Harness modules that only observe and render state. They grant, validate,
# publish, and dispatch nothing, so a change to one of them keeps
# proportionate review instead of the high-risk gate. Every other file under
# pipeline/ stays an authority surface; adding a module here is itself an
# authority-surface change.
OBSERVATIONAL_MODULES: frozenset[str] = frozenset({
    "pipeline/orient.py",
    "pipeline/status.py",
    "pipeline/status_desktop.py",
    "pipeline/status_team_store.py",
})

_MAILBOX_SENT = "coordination/mailbox/sent/"
_REPORT_SUFFIX = "-verification-report.md"


class AdmissionError(RuntimeError):
    """The admitted range or its evidence cannot be resolved."""


@dataclass
class Coverage:
    """One admissible report and the commits its reviewed range contains."""

    path: str
    verdict: str
    risk_class: str
    reviewed_commits: frozenset[str]


@dataclass
class Outcome:
    base: str
    head: str
    authority_commits: dict[str, tuple[str, ...]] = field(default_factory=dict)
    coverages: list[Coverage] = field(default_factory=list)
    blocking_failures: list[tuple[str, frozenset[str]]] = field(default_factory=list)
    skipped_reports: list[tuple[str, str]] = field(default_factory=list)
    invalid_reports: list[tuple[str, str]] = field(default_factory=list)
    uncovered: dict[str, tuple[str, ...]] = field(default_factory=dict)
    artifact_mutations: list[str] = field(default_factory=list)
    case_collisions: list[str] = field(default_factory=list)

    @property
    def admitted(self) -> bool:
        return (
            not self.uncovered
            and not self.blocking_failures
            and not self.invalid_reports
            and not self.artifact_mutations
            and not self.case_collisions
        )


def _git_bytes(root: Path, *args: str, input_data: bytes | None = None) -> bytes:
    """Git's exact output bytes: artifact blobs and NUL-separated path lists.

    A timeout is not an AdmissionError. Callers read some AdmissionErrors as
    "this path is absent", and a hung read must never pass for that.
    """

    result = git_runner.run_git(root, args, mode="authority", input_data=input_data)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise AdmissionError(detail or f"git {' '.join(args)} failed")
    return result.stdout


def _blob_at(root: Path, commit: str, path: str) -> bytes | None:
    """The file bytes at ``commit:path``, or None when the commit has none.

    A path with no entry at ``commit`` is absent, and so is a submodule
    (gitlink) entry, which holds no file: the caller then reads the base copy.
    A failed read, an entry whose object this clone lacks, and any other entry
    that names something but a blob raise, so they can never pass for an
    absent report, as a failed ``git show`` did.
    """

    if "\n" in path or "\r" in path:
        # cat-file reads one name per line and drops a trailing CR.
        raise AdmissionError(f"cannot read a path with a line break: {_shown(path)}")
    name = f"{commit}:{path}".encode("utf-8", "surrogateescape")
    answer = _git_bytes(root, "cat-file", "--batch", input_data=name + b"\n")
    header, separator, rest = answer.partition(b"\n")
    if header == name + b" missing":
        # cat-file also says "missing" for an entry whose object this clone
        # lacks (a damaged object store), and Git before 2.51 for a gitlink,
        # so the commit's own listing decides.
        mode = _entry_mode(root, commit, path)
        if mode is None or mode == b"160000":
            return None
        raise AdmissionError(
            f"{_shown(path)} at {commit} names an object this repository does not have"
        )
    words = header.split(b" ")
    if len(words) == 2 and words[1] == b"submodule":
        return None  # a gitlink to a commit this repository lacks
    if len(words) != 3 or not separator or not words[2].isdigit():
        raise AdmissionError(f"git cat-file gave no object for {_shown(path)} at {commit}")
    size = int(words[2])
    if rest[size:] != b"\n":
        raise AdmissionError(f"git cat-file returned a truncated {_shown(path)} at {commit}")
    if words[1] == b"commit" and _entry_mode(root, commit, path) == b"160000":
        return None
    if words[1] != b"blob":
        raise AdmissionError(f"{_shown(path)} at {commit} is a {words[1].decode('ascii', 'replace')}, not a file")
    return rest[:size]


def _entry_mode(root: Path, commit: str, path: str) -> bytes | None:
    """The mode of the tree entry named exactly ``path`` at ``commit``, or None.

    Git rewrites a pathspec (a backslash on Windows, ".", ".." and empty
    segments), and an argument cannot carry bytes that are not UTF-8, so such
    a name is refused rather than looked up as another one.
    """

    if (
        "\\" in path
        or any(part in ("", ".", "..") for part in path.split("/"))
        or any("\ud800" <= char <= "\udfff" for char in path)
    ):
        raise AdmissionError(f"cannot confirm what {_shown(path)} names at {commit}")
    listing = _git_bytes(
        root, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", commit, "--", path
    )
    for record in listing.split(b"\0"):
        meta, tab, entry = record.partition(b"\t")
        if tab and entry == path.encode("utf-8"):
            return meta.split(b" ", 1)[0]
    return None


_C_ESCAPES = {
    0x07: "\\a", 0x08: "\\b", 0x09: "\\t", 0x0A: "\\n", 0x0B: "\\v",
    0x0C: "\\f", 0x0D: "\\r", 0x22: '\\"', 0x5C: "\\\\",
}


def _shown(path: str) -> str:
    """A path for a report line: as it is, or quoted as Git quotes it.

    Bytes that are not UTF-8 (held as surrogates) would crash a UTF-8 stdout,
    and control, format, and line-separator characters can break or disguise
    the line, so such a name, or one with a quote or backslash that its quoted
    form could be confused with, is shown with Git's quoting.
    """

    if not any(
        char in '"\\' or unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        for char in path
    ):
        return path
    raw = b"".join(
        # A surrogate that no undecodable byte became has no bytes to show.
        char.encode("utf-8", "backslashreplace" if "\ud800" <= char < "\udc80" else "surrogateescape")
        for char in path
    )
    shown = "".join(
        _C_ESCAPES.get(byte) or (chr(byte) if 0x20 <= byte < 0x7F else f"\\{byte:03o}")
        for byte in raw
    )
    return f'"{shown}"'


def _git(root: Path, *args: str, input_data: str | None = None) -> str:
    """Git's output as text, decoded as UTF-8 in this process, never by locale."""

    raw = _git_bytes(
        root, *args, input_data=None if input_data is None else input_data.encode("utf-8")
    )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AdmissionError(f"git {args[0]} output is not UTF-8") from exc


def resolve_range(root: Path, base: str | None, head: str | None) -> tuple[str, str]:
    resolved_head = _git(root, "rev-parse", (head or "HEAD") + "^{commit}").strip()
    if base:
        resolved_base = _git(root, "rev-parse", base + "^{commit}").strip()
        return resolved_base, resolved_head
    # Model the integration target when it exists. CI supplies immutable
    # base/head SHAs explicitly; repositories without a remote fall back to
    # their local main branch.
    for candidate in ("origin/main", "main"):
        try:
            resolved_base = _git(
                root, "merge-base", candidate, resolved_head
            ).strip()
        except AdmissionError:
            continue
        return resolved_base, resolved_head
    raise AdmissionError(
        "cannot resolve a base: pass --base or provide origin/main or main"
    )


def _surface_pathspecs() -> list[str]:
    """Match every surface case-insensitively; keep exclusions byte-exact.

    Git pathspecs are case-sensitive by default, so `agents.md` or
    `PIPELINE/json.py` would otherwise touch "no authority surface" while a
    case-insensitive checkout resolves them onto AGENTS.md and pipeline/.
    `icase` is merged into an entry's existing magic (a second `:(...)`
    prefix would be read as part of the pattern). Exclusions stay exact, so
    a case variant of an observational module fails closed as authority.
    """

    specs: list[str] = []
    for surface in AUTHORITY_SURFACES:
        surface = surface.rstrip("/")
        if surface.startswith(":("):
            magic, _, pattern = surface[2:].partition(")")
            specs.append(f":(icase,{magic}){pattern}")
        else:
            specs.append(f":(icase){surface}")
    return specs + [
        f":(exclude){module}" for module in sorted(OBSERVATIONAL_MODULES)
    ]


def _caseless(name: str) -> str:
    """Canonical caseless form (Unicode D145): one name to a folding filesystem."""

    return unicodedata.normalize(
        "NFD", unicodedata.normalize("NFD", name).casefold()
    )


def _added_paths(root: Path, base: str, head: str) -> dict[str, set[str]]:
    """Map each range commit to the paths it adds against any of its parents."""

    return _range_paths(root, base, head, "--no-renames", "--diff-filter=A")


def _range_paths(root: Path, base: str, head: str, *options: str) -> dict[str, set[str]]:
    """Map each range commit to the paths its parent diffs list, per ``options``."""

    revisions = _git(root, "rev-list", f"{base}..{head}")
    output = _git_bytes(
        root,
        "diff-tree",
        "--stdin",
        "--root",
        "-m",
        "-r",
        "-z",
        "--name-only",
        "--format=%x00%H",
        *options,
        input_data=revisions.encode("ascii"),
    )
    # With -z every commit header is an empty field, then the commit ID, then
    # one newline before the first path. A path is never empty, so no file
    # name can forge a header. Commits that list no path print no header.
    fields = output.split(b"\0")
    listed: dict[str, set[str]] = {}
    commit: str | None = None
    index = 0
    while index < len(fields):
        item = fields[index]
        index += 1
        if not item:
            if index == len(fields):
                break
            commit = fields[index].decode("ascii", "replace")
            if not pair.SHA_RE.fullmatch(commit):
                raise AdmissionError("unexpected git diff-tree header")
            index += 1
            if index < len(fields) and fields[index].startswith(b"\n"):
                fields[index] = fields[index][1:]
            continue
        if commit is None:
            raise AdmissionError("unexpected git diff-tree output")
        listed.setdefault(commit, set()).add(item.decode("utf-8", "surrogateescape"))
    return listed


def _case_collisions(root: Path, base: str, head: str) -> list[str]:
    """Refuse paths that a case-insensitive checkout cannot keep apart.

    Windows and macOS resolve names case-insensitively (APFS also ignores
    Unicode normalization). A tree holding both `AGENTS.md` and `agents.md`,
    or `pipeline/` and `PIPELINE/json.py`, checks out with one spelling
    overwriting or joining the other, beneath every exact-path check. So in
    each range commit, every added path and each of its directories must be
    the only spelling of its caseless name in that commit's tree, checked per
    parent diff like every other rule here. A name whose caseless form is
    ASCII must itself be ASCII: `AGENTſ.md` serves only to alias `AGENTS.md`.
    A collision inherited unchanged from the base is not this range's.
    """

    problems: list[str] = []
    for commit, paths in _added_paths(root, base, head).items():
        listing = _git_bytes(root, "ls-tree", "-r", "-z", "--full-tree", "--name-only", commit)
        spellings: dict[str, set[str]] = {}
        for raw in listing.split(b"\0"):
            if not raw:
                continue
            parts = raw.decode("utf-8", "surrogateescape").split("/")
            for depth in range(1, len(parts) + 1):
                prefix = "/".join(parts[:depth])
                spellings.setdefault(_caseless(prefix), set()).add(prefix)
        for path in sorted(paths):
            parts = path.split("/")
            twins: list[str] = []
            for depth in range(1, len(parts) + 1):
                prefix = "/".join(parts[:depth])
                twins = sorted(spellings.get(_caseless(prefix), set()) - {prefix})
                if twins:
                    break
            if twins:
                problems.append(
                    f"{commit}: {_shown(path)} and {', '.join(map(_shown, twins))} "
                    "are one name on case-insensitive checkouts"
                )
            elif any(not part.isascii() and _caseless(part).isascii() for part in parts):
                problems.append(
                    f"{commit}: {_shown(path)} spells an ASCII name with other characters, "
                    "which case-insensitive checkouts resolve onto that name"
                )
    return sorted(problems)


def authority_commits(root: Path, base: str, head: str) -> dict[str, tuple[str, ...]]:
    """Map each range commit touching an authority surface to those paths.

    NUL-separated output: a line-based reader would take a root-level surface
    named like its commit marker (``__admission_commit__:x.py``) for a header.
    """

    return {
        commit: tuple(sorted(paths))
        for commit, paths in _range_paths(
            root, base, head, "--", *_surface_pathspecs()
        ).items()
    }


def _artifact_changes(root: Path, base: str, head: str) -> tuple[list[str], list[str]]:
    """Inspect every parent diff, not just the net tree, so restore cannot erase tampering.

    This protects evidence in the supplied history, not discarded/unpublished branches.
    Legacy paths are still discovered for the existing reader but do not acquire a new
    publication grammar. Rename detection is disabled: moving an artifact deletes it.
    """
    marker = "__artifact_commit__:"
    revisions = _git(root, "rev-list", f"{base}..{head}")
    output = _git(
        root,
        "diff-tree",
        "--stdin",
        "--root",
        "-m",
        "-r",
        "--no-renames",
        f"--format={marker}%H",
        "--name-status",
        "--diff-filter=AMRTD",
        "--",
        _MAILBOX_SENT.rstrip("/"),
        input_data=revisions,
    )
    paths: set[str] = set()
    mutations: set[str] = set()
    commit = ""
    for line in output.splitlines():
        if line.startswith(marker):
            commit = line[len(marker):]
            continue
        if not line:
            continue
        change, path = line.split("\t", 1)
        paths.add(path)
        if change != "A" and (pair.REQUEST_RE.fullmatch(path) or pair.REPORT_RE.fullmatch(path)):
            mutations.add(f"{commit}: {change} {path}")
    return sorted(paths), sorted(mutations)


def _known_kinds_at(root: Path, head: str) -> frozenset[str]:
    """Read the candidate commit's kind registry, never checkout bytes."""

    text = _git(root, "show", f"{head}:coordination/mailbox/kinds.txt")
    kinds = frozenset(
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    required = {"verify-request", "verification-report"}
    if not required <= kinds:
        raise AdmissionError(
            "candidate mailbox kind registry lacks formal review kinds"
        )
    return kinds


def _validate_current_envelope(raw: bytes, path: str, kinds: frozenset[str]) -> None:
    try:
        envelope = protocol_mailbox.validate_event_envelope_bytes(raw, path, kinds=kinds)
    except protocol_mailbox.EnvelopeError as exc:
        raise pair.CompactPairError(str(exc)) from exc
    problem = protocol_mailbox.new_write_envelope_problem(
        envelope.group("kind"),
        envelope.group("sender"),
        envelope.group("recipient"),
    )
    if problem is not None:
        raise pair.CompactPairError(problem)


def _reject_report(outcome: Outcome, path: str, reason: str) -> None:
    """A report that cannot be validated never admits; a canonical one blocks."""

    outcome.skipped_reports.append((path, reason))
    if pair.REPORT_RE.fullmatch(path):
        outcome.invalid_reports.append((path, reason))


def _introduction_commit(root: Path, head: str, path: str) -> str:
    commit = _git(
        root, "--literal-pathspecs", "log", "--full-history", "--diff-filter=A", "--format=%H",
        "-1", head, "--", path,
    ).strip()
    if len(commit) != 40:
        raise AdmissionError(f"cannot resolve introduction commit for {path}")
    return commit


def _reviewed_commits(root: Path, request: pair.VerifyRequest) -> frozenset[str]:
    # Request binding already resolved both ends, so a Git failure here is an
    # environment error. Treating it as an empty range would let a FAIL stop
    # blocking; the AdmissionError ends the evaluation instead.
    output = _git(
        root,
        "rev-list",
        f"{request.reviewed_base}..{request.reviewed_head}",
    )
    return frozenset(line.strip() for line in output.splitlines() if line.strip())


def _coverage_commits(
    root: Path,
    report: pair.VerificationReport,
    request: pair.VerifyRequest,
    reports_by_ref: dict[
        tuple[str, str], tuple[pair.VerificationReport, pair.VerifyRequest]
    ],
) -> frozenset[str]:
    commits = set(_reviewed_commits(root, request))
    seen: set[tuple[str, str]] = set()
    while report.supersedes in reports_by_ref and report.supersedes not in seen:
        seen.add(report.supersedes)
        report, request = reports_by_ref[report.supersedes]
        commits.update(_reviewed_commits(root, request))
    return frozenset(commits)


def _commit_parents(root: Path, commit: str) -> tuple[str, ...]:
    return tuple(_git(root, "show", "-s", "--format=%P", commit).split())


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    result = git_runner.run_git(
        root,
        ("merge-base", "--is-ancestor", ancestor, descendant),
        mode="authority",
        text=True,
    )
    if result.returncode not in (0, 1):
        detail = result.stderr.strip() or result.stdout.strip()
        raise AdmissionError(detail or "git merge-base --is-ancestor failed")
    return result.returncode == 0


def _only_commit_path(root: Path, parent: str, commit: str, path: str) -> bool:
    return _git(
        root, "diff-tree", "--no-commit-id", "--name-only", "-r", parent, commit
    ).splitlines() == [path]


def _inherited_clean_merge_commits(
    root: Path,
    report: pair.VerificationReport,
    request: pair.VerifyRequest,
    report_commit: str,
    candidates: dict[str, tuple[str, ...]],
) -> frozenset[str]:
    """Cover only a byte-clean merge of one exact reviewed artifact pair."""

    if not (
        _commit_parents(root, report.request_commit) == (request.reviewed_head,)
        and _only_commit_path(
            root, request.reviewed_head, report.request_commit, report.request_path
        )
        and _commit_parents(root, report_commit) == (report.request_commit,)
        and _only_commit_path(root, report.request_commit, report_commit, report.path)
    ):
        return frozenset()

    report_tree = _git(root, "rev-parse", f"{report_commit}^{{tree}}").strip()
    inherited: set[str] = set()
    for commit in candidates:
        parents = _commit_parents(root, commit)
        if (
            len(parents) == 2
            and parents[1] == report_commit
            and _is_ancestor(root, parents[0], request.reviewed_head)
            and _git(root, "rev-parse", f"{commit}^{{tree}}").strip() == report_tree
        ):
            inherited.add(commit)
    return frozenset(inherited)


@pair.request_read_scope()
def evaluate(root: Path, base: str, head: str) -> Outcome:
    outcome = Outcome(base=base, head=head)
    touched_events, outcome.artifact_mutations = _artifact_changes(root, base, head)
    outcome.case_collisions = _case_collisions(root, base, head)
    if outcome.artifact_mutations or outcome.case_collisions:
        return outcome
    outcome.authority_commits = authority_commits(root, base, head)
    if not outcome.authority_commits:
        return outcome

    kinds = _known_kinds_at(root, head)
    parsed: dict[str, tuple[pair.VerificationReport, pair.VerifyRequest]] = {}
    introductions: dict[str, str] = {}
    carried_from_base: set[str] = set()
    for path in (item for item in touched_events if item.endswith(_REPORT_SUFFIX)):
        introduction = _introduction_commit(root, head, path)
        raw = _blob_at(root, head, path)
        if raw is None:
            # Retiring history is allowed, but trusted-base verdicts still
            # govern until a valid superseding report exists.
            raw = _blob_at(root, base, path)
            if raw is None:
                outcome.skipped_reports.append(
                    (path, "absent at integration base and candidate head")
                )
                continue
            carried_from_base.add(path)
        else:
            if raw != _blob_at(root, introduction, path):
                raise AdmissionError(f"immutable review artifact changed: {path}")
        try:
            _validate_current_envelope(raw, path, kinds)
            report = pair.parse_verification_report_committed_bytes(root, path, raw)
        except pair.CompactPairError as exc:
            _reject_report(outcome, path, f"unparseable: {exc}")
            continue
        # Trusted PR admission deliberately keeps the checkout at the base and
        # reads the fetched candidate by explicit SHA. Supersession ancestry
        # must use that same candidate history, not the checkout's literal HEAD.
        # Structure only here: whether a verdict exists, blocks, or can be
        # superseded must not change when a model is later retired (D5).
        violations = pair.validate_published_report(
            root, report, introduction, history_head=head, current_admission=False
        )
        if violations:
            _reject_report(outcome, path, "; ".join(violations))
            continue
        try:
            request = pair.request_for_report(root, report, current_admission=False)
        except pair.CompactPairError as exc:
            _reject_report(outcome, path, f"request binding invalid: {exc}")
            continue
        parsed[path] = report, request
        introductions[path] = introduction

    # Only an admitting verdict must also pass today's model admission, both
    # to admit and to retire another verdict through Supersedes: a model the
    # reviewer list does not admit must not override an admitted reviewer's
    # FAIL. A FAIL's own Supersedes edge counts by structure, since it can only
    # block more. check_coordination stays structural, so retiring a model
    # never revives a historical FAIL on the integration branch.
    not_current: dict[str, list[str]] = {
        path: pair.validate_published_report(
            root, report, introductions[path], history_head=head, current_admission=True
        )
        for path, (report, _request) in parsed.items()
        if report.verdict in pair.ADMITTING_VERDICTS
    }
    superseded = {
        report.supersedes
        for path, (report, _request) in parsed.items()
        if report.supersedes and not not_current.get(path)
    }
    reports_by_ref = {
        (path, introductions[path]): item for path, item in parsed.items()
    }

    for path, (report, request) in sorted(parsed.items()):
        if (path, introductions[path]) in superseded:
            outcome.skipped_reports.append((path, "superseded by a later report"))
            continue
        if report.verdict not in pair.ADMITTING_VERDICTS:
            outcome.skipped_reports.append(
                (path, f"verdict {report.verdict} does not admit")
            )
            # The parser refuses any publisher outside the formal reviewers
            # (protocol_mailbox.formal_review_route_problem), so every parsed
            # FAIL is a formal reviewer's.
            if report.verdict == "FAIL":
                failed_commits = _coverage_commits(
                    root, report, request, reports_by_ref
                )
                failed_commits &= outcome.authority_commits.keys()
                if failed_commits or path in carried_from_base:
                    outcome.blocking_failures.append((path, frozenset(failed_commits)))
            continue
        if not_current[path]:
            outcome.skipped_reports.append(
                (path, "not currently admitted: " + "; ".join(not_current[path]))
            )
            continue
        if request.risk_class != pair.HIGH_RISK_CONTROL:
            outcome.skipped_reports.append(
                (
                    path,
                    "authority surfaces require an explicit "
                    f"{pair.HIGH_RISK_CONTROL} review "
                    f"(request declares {request.risk_class})",
                )
            )
            continue
        outcome.coverages.append(
            Coverage(
                path=path,
                verdict=report.verdict,
                risk_class=request.risk_class,
                reviewed_commits=(
                    _coverage_commits(root, report, request, reports_by_ref)
                    | _inherited_clean_merge_commits(
                        root,
                        report,
                        request,
                        introductions[path],
                        outcome.authority_commits,
                    )
                ),
            )
        )

    covered: set[str] = set()
    for coverage in outcome.coverages:
        covered |= coverage.reviewed_commits
    outcome.uncovered = {
        commit: paths
        for commit, paths in outcome.authority_commits.items()
        if commit not in covered
    }
    return outcome


def render(outcome: Outcome, *, verbose: bool = False) -> str:
    lines = [
        "ADMISSION GATE — risk-aware integration check "
        f"({outcome.base[:12]}..{outcome.head[:12]})"
    ]
    if outcome.artifact_mutations:
        lines.extend(f"  immutable artifact changed: {item}" for item in outcome.artifact_mutations)
        lines.append("  RESULT: BLOCKED — published formal artifacts are append-only")
        lines.append("  remedy: retain original artifacts and publish a valid Supersedes report")
    if outcome.case_collisions:
        lines.extend(f"  colliding path added: {item}" for item in outcome.case_collisions)
        lines.append(
            "  RESULT: BLOCKED — the range adds a path that case-insensitive "
            "checkouts cannot keep apart from another spelling"
        )
        lines.append(
            "  remedy: rewrite the range so no commit adds a second spelling of an existing name"
        )
    if outcome.artifact_mutations or outcome.case_collisions:
        return "\n".join(lines)
    if not outcome.authority_commits:
        lines.append(
            "  no authority-surface commits in range — admitted without review "
            "requirement (ordinary/material verification still applies)"
        )
        return "\n".join(lines)
    lines.append(
        f"  authority-surface commits: {len(outcome.authority_commits)}"
    )
    for coverage in outcome.coverages:
        lines.append(
            f"  admissible report: {coverage.path} "
            f"[{coverage.verdict}, {coverage.risk_class}]"
        )
    invalid = set(outcome.invalid_reports)
    skipped = [item for item in outcome.skipped_reports if item not in invalid]
    if verbose:
        for path, reason in skipped:
            lines.append(f"  non-admitting report: {path} — {reason}")
    elif skipped:
        lines.append(
            f"  non-admitting reports: {len(skipped)} (use --verbose for paths)"
        )
        for reason, count in Counter(reason for _path, reason in skipped).most_common():
            lines.append(f"    {count} x {reason}")
    for path, reason in outcome.invalid_reports:
        lines.append(f"  invalid formal report: {path} — {reason}")
    for path, commits in outcome.blocking_failures:
        lines.append(
            f"  active FAIL: {path} [{len(commits)} authority commit(s) in range]"
        )
    if outcome.admitted:
        lines.append(
            "  RESULT: structurally admitted — every authority commit is covered "
            "by declared review evidence (runtime reviewer identity is externally attested)"
        )
        return "\n".join(lines)
    lines.append(
        "  RESULT: BLOCKED — active FAIL, invalid formal report, "
        "or uncovered authority-surface commit"
    )
    for commit, paths in sorted(outcome.uncovered.items()):
        lines.append(f"    {commit[:12]} touches {', '.join(map(_shown, paths))}")
    lines.append(
        "  remedy: explicitly supersede active FAILs and obtain a committed "
        f"GO/NITS {pair.HIGH_RISK_CONTROL} review for uncovered commits"
    )
    if outcome.invalid_reports:
        lines.append(
            "  remedy: rewrite the unmerged range without each invalid report, "
            "then republish it with bin/pipeline review accept"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bin/pipeline check admission", description=__doc__
    )
    parser.add_argument("--root", type=Path, default=Path(_REPO_ROOT))
    parser.add_argument(
        "--base",
        help="admitted range base (default: origin/main, then local main)",
    )
    parser.add_argument("--head", help="admitted range head (default: HEAD)")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="list every non-admitting historical report",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        base, head = resolve_range(root, args.base, args.head)
        if base == head:
            print(
                "ADMISSION GATE — empty range (base equals head); nothing to admit"
            )
            return 0
        outcome = evaluate(root, base, head)
    except AdmissionError as exc:
        print(f"ADMISSION GATE — environment error: {exc}", file=sys.stderr)
        return 2
    except subprocess.TimeoutExpired as exc:
        print(f"ADMISSION GATE — environment error: git timed out: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"ADMISSION GATE — environment error: cannot run Git: {exc}", file=sys.stderr)
        return 2
    print(render(outcome, verbose=args.verbose))
    return 0 if outcome.admitted else 1


if __name__ == "__main__":
    raise SystemExit(main())
