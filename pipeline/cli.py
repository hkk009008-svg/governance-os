#!/usr/bin/env python3
"""One small command dispatcher for the desktop-team harness.

Each entry point is called with no arguments and parses ``sys.argv[1:]``;
``sys.argv[0]`` is the full command name, ``bin/pipeline <words>``. argparse
would shorten that to its basename, so every entry point names its parser's
``prog`` explicitly (tests/unit/test_cli_dispatch.py checks each usage line).
"""

from __future__ import annotations

import codecs
import importlib
import sys
from pathlib import Path


# Only pipeline/ is importable. The repository root never goes on sys.path, so
# a root-level <name>.py cannot replace a pipeline module or a standard-library
# module. Run as a script, pipeline/ is already sys.path[0]; the insert covers
# runs without it (``python -P``, ``PYTHONSAFEPATH``).
_PIPELINE_DIR = str(Path(__file__).resolve().parent)
if _PIPELINE_DIR not in sys.path:
    sys.path.insert(0, _PIPELINE_DIR)


COMMANDS: dict[tuple[str, ...], tuple[str, str, str]] = {
    ("status",): ("status", "main", "current apps, transport, Git, and review state"),
    ("orient",): ("orient", "main", "one compact task-start digest"),
    ("check",): ("governance_verify_all", "main", "proportionate repository checks"),
    ("check", "coordination"): ("check_coordination", "main", "current formal-review state"),
    ("check", "admission"): ("ci_admission_gate", "main", "authority-range admission"),
    ("review", "request"): ("compact_pair_loop", "review_request_main", "compose a request body"),
    ("review", "validate"): ("compact_pair_loop", "review_validate_main", "validate a candidate artifact"),
    ("review", "publish"): ("review_flow", "publish_main", "compose, publish, and commit a request"),
    ("review", "accept"): ("review_flow", "accept_main", "publish and commit a bound report"),
    ("review", "land-check"): ("review_flow", "land_check_main", "check a reviewed chain can land"),
    ("mail", "send"): ("mailbox_writer", "send_main", "publish a formal artifact"),
    ("team",): ("team", "main", "desktop-app team transport"),
    ("preflight",): ("harness_preflight", "main", "desktop-app integration checks"),
}


def _usage() -> str:
    rows = [(" ".join(command), target[2]) for command, target in COMMANDS.items()]
    width = max(len(name) for name, _ in rows)
    lines = [
        "bin/pipeline — local harness for Codex, Claude, and Antigravity",
        "",
        "Commands:",
    ]
    lines += [f"  {name:<{width}}  {help_text}" for name, help_text in sorted(rows)]
    lines += ["", "Run a command with --help for its arguments."]
    return "\n".join(lines)


def _resolve(argv: list[str]) -> tuple[tuple[str, ...], tuple[str, str, str], list[str]] | None:
    for width in (2, 1):
        key = tuple(argv[:width])
        if key in COMMANDS:
            return key, COMMANDS[key], argv[width:]
    return None


def _prefer_utf8(stream, target: str = "utf-8") -> None:
    """Use UTF-8 on a redirected stream that would use a legacy code page.

    Outside UTF-8 mode, Python decodes a piped Windows stdin and encodes a
    redirected stdout with the ANSI code page (cp949, cp1252, ...). An em dash
    in fixed text or an arrow in an artifact subject then raised
    UnicodeEncodeError, and an artifact body piped to ``mail send`` or
    ``review publish`` was read as mojibake. bin/pipeline avoids both with
    PYTHONUTF8=1; a direct ``python pipeline/cli.py`` run gets the same
    encoding here, before anything is read or written. A terminal's encoding is
    the user's (a Windows console is UTF-8 already), so terminals, captured
    streams without ``reconfigure``, and absent streams are left alone; the
    stream's error handler is kept. Piped input uses ``utf-8-sig``: a Windows
    PowerShell host whose console input encoding has a preamble starts every
    native pipe with a byte order mark, which would otherwise begin the body.
    A UTF-8 ``$OutputEncoding`` with a preamble adds a second one, so the
    readers of piped bodies also drop any further leading marks.
    """
    reconfigure = getattr(stream, "reconfigure", None)
    encoding = getattr(stream, "encoding", None)
    if reconfigure is None or not encoding:
        return
    try:
        if stream.isatty() or codecs.lookup(encoding).name == target:
            return
    except (LookupError, OSError, ValueError):
        return
    reconfigure(encoding=target, errors=stream.errors)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] in {"-h", "--help", "help"}:
        print(_usage())
        return 0
    resolved = _resolve(arguments)
    if resolved is None:
        print(f"bin/pipeline: unknown command {' '.join(arguments[:2])!r}\n", file=sys.stderr)
        print(_usage(), file=sys.stderr)
        return 2
    key, (module_name, entrypoint, _help), rest = resolved
    module = importlib.import_module(module_name)
    sys.argv = [f"bin/pipeline {' '.join(key)}", *rest]
    return int(getattr(module, entrypoint)() or 0)


if __name__ == "__main__":
    _prefer_utf8(sys.stdin, "utf-8-sig")
    for _stream in (sys.stdout, sys.stderr):
        _prefer_utf8(_stream)
    raise SystemExit(main())
