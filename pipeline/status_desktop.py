"""Compact desktop-team readiness collection and rendering."""

from __future__ import annotations

import unicodedata
from pathlib import Path

from status_team_store import TEAM_MEMBERS

# Controls (C0, DEL, C1), format characters such as bidi overrides,
# surrogates, and the line and paragraph separators.
_INERT_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def display_line(text: str) -> str:
    """``text`` as one inert terminal line, each unsafe character escaped.

    Focus notes, member names, artifact names and subjects, and error details
    come from peers or the filesystem. Printed verbatim, a vertical tab, NEL,
    or U+2028 starts a line that reads as the digest's own, and an ESC or CSI
    sequence rewrites the terminal. Those characters are shown as their
    Python escapes instead; JSON output keeps the raw values.
    """
    return "".join(
        char.encode("unicode_escape").decode("ascii")
        if unicodedata.category(char) in _INERT_CATEGORIES
        else char
        for char in text
    )


def _readiness_rows(results: list) -> dict[str, dict]:
    return {
        result.harness: {
            "ready": result.ok,
            "detail": result.detail,
            "remedy": result.remedy or None,
        }
        for result in results
    }


def collect_desktop_readiness(repo_root: Path, *, desktop: bool | None = None) -> dict:
    """Inspect project configs, and app bundles where they can exist.

    App bundle checks run only on macOS unless ``desktop`` forces them; other
    hosts report the bindings truthfully instead of three phantom failures.
    """

    try:
        import harness_preflight  # type: ignore

        if desktop is None:
            desktop = harness_preflight.desktop_checks_default()
        apps = _readiness_rows(harness_preflight.check_apps()) if desktop else {}
        manifests = _readiness_rows(harness_preflight.check_team_configs(repo_root))
    except Exception as exc:
        return {
            "state": "unavailable",
            "ready": None,
            "apps": {},
            "apps_checked": bool(desktop),
            "manifests": {},
            "detail": str(exc),
            "live_handshake": "not-run",
        }
    complete = set(manifests) == set(TEAM_MEMBERS) and (
        not desktop or set(apps) == set(TEAM_MEMBERS)
    )
    ready = complete and all(
        row["ready"] for row in (*apps.values(), *manifests.values())
    )
    return {
        "state": "ready" if ready else "needs-attention",
        "ready": ready,
        "apps": apps,
        "apps_checked": desktop,
        "manifests": manifests,
        "detail": (
            ("static app and project-config checks passed" if desktop
             else "project-config checks passed; app bundles are checked only on macOS")
            if ready
            else "one or more app/config checks failed"
        ),
        "live_handshake": "not-run; use `bin/pipeline preflight`",
    }


def _readiness_labels(rows: dict) -> str:
    return " ".join(
        f"{member}={'ready' if rows.get(member, {}).get('ready') else 'FAIL'}"
        for member in TEAM_MEMBERS
    )


def render_orientation_snapshot(snapshot: dict, *, verbose: bool = False) -> str:
    """Render compact readiness plus every pending formal request."""

    git = snapshot["git"]
    desktop = snapshot["desktop"]
    transport = snapshot["team_transport"]
    lines = [
        f"Pipeline desktop-team snapshot {snapshot['generated_at']}",
        f"Git: {git['sha']} branch={git['branch']} dirty={git['dirty']}",
    ]
    if desktop["state"] == "unavailable":
        lines.append(f"Desktop readiness: unavailable ({desktop['detail']})")
    else:
        if desktop.get("apps_checked", bool(desktop.get("apps"))):
            lines.append(f"Apps: {_readiness_labels(desktop['apps'])}")
        else:
            lines.append("Apps: bundle identity is checked only on macOS")
        lines.append(f"App configs: {_readiness_labels(desktop['manifests'])}")
        failed = [
            row
            for group in (desktop["apps"], desktop["manifests"])
            for row in group.values()
            if not row["ready"]
        ]
        lines.append(
            f"Readiness issue: {failed[0]['detail']}"
            if failed
            else "Live handshakes: not run (use `bin/pipeline preflight`)"
        )
    if transport["state"] == "ready":
        registered = ",".join(sorted(transport["members"])) or "none"
        pending = " ".join(
            f"{member}={transport['pending'][member]}" for member in TEAM_MEMBERS
        )
        lines.extend(
            [
                f"Team transport: ready registered={registered} pending[{pending}]",
                "Messages: "
                f"queued={transport['queued_messages']} "
                f"acknowledgement-receipts={transport['acknowledgement_receipts']} "
                f"reply-messages={transport['reply_messages']}",
            ]
        )
        for member in TEAM_MEMBERS:
            focus = transport.get("members", {}).get(member, {}).get("focus")
            if focus:
                lines.append(f"  {member} focus: {focus}")
    elif transport["state"] == "absent":
        lines.append("Team transport: not initialized (status did not create it)")
    else:
        lines.append(
            f"Team transport: unavailable ({transport.get('detail', 'unknown error')})"
        )
    review = snapshot.get("formal_review")
    if review is not None:
        current = review.get("current_request")
        pending = review.get("pending_requests", [current] if current else [])
        # A failed review always sets the blocker, so it needs no branch here.
        blocker = review.get("blocker")
        if blocker:
            lines.append(f"Formal review: BLOCKED ({blocker})")
        elif pending:
            lines.append(f"Formal review: {len(pending)} pending")
        else:
            lines.append("Formal review: none")
        for request in pending:
            commit = request.get("commit") or "uncommitted"
            lines.append(
                f"  Pending: {request['path']}@{commit} reviewer={request['reviewer']}"
            )
        gate = review["gate"]
        health = (
            f"Mailbox health: {gate['status']} ({gate['fatal']} fatal, "
            f"{gate['advisory']} advisory, "
            f"{gate.get('failed_review', 0)} failed)"
        )
        historical = review.get("historical_failed_reviews") or []
        if historical and not verbose:
            health += "; details: status --verbose"
        lines.append(health)
        if verbose:
            for item in historical:
                lines.append(
                    f"  Historical FAIL: {item['report_path']}@{item['report_commit']} "
                    f"for {item['request_path']}@{item['request_commit']}"
                )
        lines.append("Integration admission: not run (use check admission --base <sha> --head <sha>)")
    return "".join(display_line(line) + "\n" for line in lines)
