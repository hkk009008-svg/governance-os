"""Repository-scoped SQLite primitives for the desktop team transport."""
from __future__ import annotations

import functools
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

if os.name == "nt":
    import team_windows


MEMBERS = ("codex", "claude", "agy")
RECIPIENTS = (*MEMBERS, "all")
MAX_BODY_BYTES = 16_384
MAX_IDEMPOTENCY_KEY_BYTES = 128
# Unanchored; ASCII only, so its character bound is also the byte bound.
IDEMPOTENCY_KEY_PATTERN = f"[A-Za-z0-9][A-Za-z0-9._:-]{{0,{MAX_IDEMPOTENCY_KEY_BYTES - 1}}}"
# MCP clients include JavaScript runtimes, so cursor and reply identifiers must
# remain exact JSON integers as well as valid SQLite INTEGER values.
MAX_MESSAGE_ID = (1 << 53) - 1
MAX_WAIT_SECONDS = 30.0
READ_LIMIT_DEFAULT = 50
MAX_READ_LIMIT = 100
# Semantics that never change per call live in the tool descriptions and the
# initialize instructions, not in every payload.
STATUS_SENT_DEFAULT = 10
MAX_STATUS_SENT = 50
POLL_INTERVAL_SECONDS = 0.2
# Self-declared working notes: one line of focus visible to every member and a
# handoff note the same member reads back in its next session. Observational.
MAX_FOCUS_BYTES = 512
MAX_HANDOFF_BYTES = 2048
CAPABILITIES = {
    "codex": ("parallel-task-orchestration", "isolated-worktrees", "long-running-goals", "workspace-implementation", "tests-and-integrations"),
    "claude": ("large-context-reasoning", "independent-diff-review", "native-claude-session-messaging", "workspace-implementation", "tests-and-visual-review"),
    "agy": ("fast-mapping-and-debugging", "premise-and-evasion-challenge", "isolated-implementation", "browser-and-artifacts", "multi-model-advice"),
}

class TeamError(ValueError):
    """The request is invalid or would cross the transport boundary."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def bounded_int(value: object, label: str, low: int, high: int) -> int:
    """Return ``value`` if it is an int (not a bool) from ``low`` to ``high``."""
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise TeamError(f"{label} must be an integer from {low} to {high}")
    return value


# Addressed to the member and not yet acknowledged by it; parameters are the
# member name three times.
UNREAD_SQL = (
    "FROM messages m WHERE m.sender!=? AND (m.recipient=? OR m.recipient='all') "
    "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.message_id=m.id AND d.member=?)"
)


def unread_state(connection: sqlite3.Connection, members=MEMBERS) -> dict[str, dict]:
    """Return each member's pending count, first unread id, and resume cursor.

    ``resume_cursor`` is the ``after_id`` that makes ``team_wait`` return
    exactly the member's unacknowledged messages. The log high-water mark is
    read first: ids only grow and acknowledgements only accumulate, so even
    outside one read transaction a message committed between the two reads
    lies above the cursor instead of being skipped.
    """
    high_water = connection.execute(
        "SELECT COALESCE(MAX(id),0) FROM messages"
    ).fetchone()[0]
    state = {}
    for member in members:
        pending, first = connection.execute(
            f"SELECT count(*), MIN(m.id) {UNREAD_SQL}", (member, member, member)
        ).fetchone()
        state[member] = {
            "pending": pending,
            "next_unread_id": first,
            "resume_cursor": high_water if first is None else first - 1,
        }
    return state


# Where POSIX Git is looked for, in order, instead of on the caller's PATH:
# under `git --exec-path=./pipeline pipeline-team` Git puts the checkout's own
# pipeline/ directory first on PATH, and a `git` found there would answer for
# the repository. /usr/bin comes first, as it always has; the others are where
# systems without /usr/bin/git (BSD packages, source builds) install it.
POSIX_GIT_SEARCH_PATH = ("/usr/bin", "/bin", "/usr/local/bin")


@functools.cache
def _posix_git() -> str:
    """The system Git, looked up once, as an absolute path to an existing file."""
    found = shutil.which("git", path=os.pathsep.join(POSIX_GIT_SEARCH_PATH))
    if found is None or not os.path.isabs(found) or not os.path.isfile(found):
        raise TeamError(
            f"no Git executable in {', '.join(POSIX_GIT_SEARCH_PATH)}: install Git "
            "there (the team transport does not look for it on PATH)"
        )
    return found


def _repository_identity(repo_root: Path) -> tuple[Path, Path]:
    root = repo_root.resolve()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    command = [
        team_windows.repository_git() if os.name == "nt" else _posix_git(),
        "--no-replace-objects", "-C", str(root), "rev-parse",
        "--show-toplevel", "--path-format=absolute", "--git-common-dir",
    ]
    # Bytes, decoded here: in text mode a decoding error inside subprocess's
    # Windows reader thread leaves the stream None instead of raising.
    completed = subprocess.run(
        command,
        env=environment, stdin=subprocess.DEVNULL, capture_output=True,
        timeout=10, check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace")
        raise TeamError(f"repo-root must identify one Git worktree: {_first_line(detail)}")
    try:
        lines = completed.stdout.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise TeamError("repo-root must identify one Git worktree: Git printed a path that is not UTF-8") from exc
    if len(lines) != 2:
        # Git older than 2.31 echoes the unknown --path-format option instead.
        raise TeamError(
            "repo-root must identify one Git worktree: git rev-parse printed "
            f"{len(lines)} lines, not 2 (Git 2.31 or newer is required)"
        )
    top, common = Path(lines[0]).resolve(), Path(lines[1]).resolve()
    if top != root or not common.is_dir():
        raise TeamError("repo-root must be the exact Git worktree root")
    if os.name == "nt":
        team_windows.validate_repository_owner(common)
        return top, common
    common_info = common.lstat()
    if common_info.st_uid != os.geteuid():
        raise TeamError("Git common directory is not owned by the current user")
    if stat.S_IMODE(common_info.st_mode) & 0o022:
        raise TeamError("Git common directory is group/world writable")
    return top, common


def _printable(text: str) -> str:
    """Text from outside this process, made safe for a one-line error message."""
    return "".join(char if char.isprintable() else "?" for char in text[:1024])


def _first_line(text: str) -> str:
    line = next((item.strip() for item in text.splitlines() if item.strip()), "")
    return _printable(line) or "git rev-parse failed"


def repository_common_dir(repo_root: Path | str) -> Path:
    """Return the validated Git common directory of an exact worktree root."""
    return _repository_identity(Path(repo_root))[1]


def mailbox_path(common_dir: Path) -> Path:
    """Locate the shared worktree mailbox without initializing it."""
    if os.name == "nt":
        # Recreating a repository at yesterday's path must get a fresh inbox.
        info = common_dir.stat()
        if not info.st_ino:
            raise TeamError("Git common directory has no stable Windows file ID")
        identity = f"{os.path.normcase(str(common_dir))}\0{info.st_dev}\0{info.st_ino}"
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return team_windows.user_store_root(create=False) / key / "messages.sqlite3"
    return common_dir / "pipeline-team" / "messages.sqlite3"


def _secure_store(common_dir: Path) -> tuple[Path, tuple[int, int]]:
    store = mailbox_path(common_dir)
    directory = store.parent
    if os.name == "nt":
        team_windows.user_store_root()
        team_windows.secure_directory(directory)
    else:
        _secure_posix_directory(directory)
    try:
        descriptor = os.open(store, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(descriptor)
    return store, _validate_store_path(common_dir, store)


def _secure_posix_directory(directory: Path) -> None:
    try:
        info = directory.lstat()
    except FileNotFoundError:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise TeamError("team store directory must be a real directory")
    if info.st_uid != os.geteuid():
        raise TeamError("team store directory must be owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise TeamError("team store directory must not be group/world accessible")


def _validate_windows_store(store: Path) -> tuple[int, int]:
    """Check the private directory and every file SQLite may open."""
    directory = store.parent
    team_windows.validate_private(directory)
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise TeamError("team store directory must be a real directory")
    info = store.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise TeamError("team store must be one regular file with one filesystem name")
    team_windows.validate_private(store)
    for suffix in ("-wal", "-shm", "-journal"):
        _validate_windows_sidecar(Path(f"{store}{suffix}"), suffix[1:])
    return info.st_dev, info.st_ino


def _validate_windows_sidecar(path: Path, kind: str) -> None:
    """Require a private single-link file or observe SQLite removing the name."""
    for delay in (0, 0.001, 0.003, 0.010):
        if delay:
            time.sleep(delay)
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1):
                raise TeamError(f"team store {kind} sidecar must be one regular file with one filesystem name")
            if info.st_nlink == 1:
                team_windows.validate_private(path)
                return
            # A Windows directory lookup can leave nlink unknown after a sharing error.
            failure = TeamError(f"team store {kind} sidecar link count could not be verified")
        except FileNotFoundError:
            return
        except OSError as error:
            failure = error
    # An ACL read can fail with ERROR_NOT_FOUND during the final unlink.
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise failure


def _validate_store_path(common_dir: Path, store: Path) -> tuple[int, int]:
    """Validate static confinement and return the database file identity.

    The owner-only directory protects against other OS users. Inode checks
    also catch ordinary path replacement, but do not attest against the local
    account that owns both the repository and this process.
    """

    if os.name == "nt":
        if store != mailbox_path(common_dir):
            raise TeamError("team store does not match its repository directory")
        return _validate_windows_store(store)
    directory = store.parent
    info = directory.lstat()
    if directory.parent.resolve() != common_dir or (
        not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
    ):
        raise TeamError("team store directory is not a real repository directory")
    if info.st_uid != os.geteuid():
        raise TeamError("team store directory is not owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise TeamError("team store directory is group/world accessible")

    info = store.lstat()
    _check_posix_file(info, "team store", links=(1,))
    for suffix in ("-wal", "-shm"):
        try:
            sidecar_info = Path(f"{store}{suffix}").lstat()
        except FileNotFoundError:
            continue
        # SQLite removes WAL/SHM files when the final connection closes. lstat
        # can race that unlink (seen on Darwin; Linux can too) and report zero
        # links. Such a file is already unreachable and therefore safe; two or
        # more links still mean a real hard-link violation.
        _check_posix_file(sidecar_info, f"team store {suffix[1:]} sidecar", links=(0, 1))
    return info.st_dev, info.st_ino


def _check_posix_file(info: os.stat_result, label: str, *, links: tuple[int, ...]) -> None:
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise TeamError(f"{label} is not one regular file")
    if info.st_uid != os.geteuid():
        raise TeamError(f"{label} is not owned by the current user")
    if info.st_nlink not in links:
        raise TeamError(f"{label} does not have exactly one filesystem name")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise TeamError(f"{label} is group/world accessible")


def inspect_store(common_dir: Path) -> tuple[Path, str | None]:
    """Locate and check the store for ``common_dir`` without creating anything.

    Returns the store path and ``None`` when it exists and passes every check
    ``Store`` applies before opening it, ``"absent"`` when it does not exist
    yet, or the refusal ``Store`` would raise.
    """
    store = mailbox_path(common_dir)
    try:
        _validate_store_path(common_dir, store)
    except FileNotFoundError:
        return store, "absent"
    except (OSError, ValueError) as exc:  # TeamError is a ValueError
        return store, str(exc)
    return store, None


def repository_binding(recorded: object, common_dir: Path, store: Path) -> str:
    """Compare the repository a store records with the one opening it.

    Returns ``"match"``, or on POSIX ``"moved"`` when the recorded path is gone
    or is the same directory under another name: the store lives inside the Git
    common directory, so a moved repository carries it along. Any other
    mismatch (a copied ``.git`` whose original still exists, or a Windows store
    key that is not this repository's) raises ``TeamError``.
    """
    current = os.path.normcase(str(common_dir))
    if recorded == current:
        return "match"
    if os.name != "nt" and isinstance(recorded, str) and os.path.isabs(recorded):
        try:
            if os.path.samefile(recorded, common_dir):
                return "moved"
        except (FileNotFoundError, NotADirectoryError):
            return "moved"
        except OSError:
            pass
    recorded_text = _printable(recorded) if isinstance(recorded, str) else "no repository"
    raise TeamError(
        "team store repository identity is missing or mismatched: "
        f"{_printable(str(store))} records {recorded_text}, not {_printable(current)}; "
        "move this repository back to the recorded path, or rename "
        f"{_printable(str(store.parent))} aside to start an empty mailbox"
    )


class Store:
    def __init__(self, repo_root: Path | str) -> None:
        self.repo_root, self.common_dir = _repository_identity(Path(repo_root))
        self.path, self._file_identity = _secure_store(self.common_dir)
        self._initialize()

    def connect(self) -> sqlite3.Connection:
        observed = _validate_store_path(self.common_dir, self.path)
        if observed != self._file_identity:
            raise TeamError("team store file was replaced after initialization")
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            observed_after_open = _validate_store_path(self.common_dir, self.path)
            if observed_after_open != self._file_identity:
                raise TeamError("team store file changed while opening")
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 10000")
        except BaseException:
            connection.close()
            raise
        return connection

    @contextmanager
    def session(self):
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        for attempt in range(50):
            try:
                self._initialize_once()
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).casefold() or attempt == 49:
                    raise
                time.sleep(0.02)

    def _initialize_once(self) -> None:
        with self.session() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS members (
                    name TEXT PRIMARY KEY CHECK (name IN ('codex','claude','agy')),
                    instance_id TEXT NOT NULL, capabilities TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    focus TEXT NOT NULL DEFAULT '', handoff TEXT NOT NULL DEFAULT ''
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT
                        CHECK(id <= {MAX_MESSAGE_ID}),
                    idempotency_key TEXT NOT NULL,
                    sender TEXT NOT NULL CHECK (sender IN ('codex','claude','agy')),
                    recipient TEXT NOT NULL CHECK (recipient IN ('codex','claude','agy','all')),
                    body TEXT NOT NULL, reply_to INTEGER REFERENCES messages(id),
                    created_at TEXT NOT NULL, UNIQUE(sender,idempotency_key)
                );
                CREATE INDEX IF NOT EXISTS messages_recipient_id ON messages(recipient,id);
                CREATE INDEX IF NOT EXISTS messages_sender_id ON messages(sender,id);
                CREATE INDEX IF NOT EXISTS messages_reply_to ON messages(reply_to)
                    WHERE reply_to IS NOT NULL;
                CREATE TRIGGER IF NOT EXISTS messages_json_safe_id
                AFTER INSERT ON messages
                WHEN NEW.id > {MAX_MESSAGE_ID}
                BEGIN
                    SELECT RAISE(ABORT, 'message id exceeds JSON-safe range');
                END;
                CREATE TABLE IF NOT EXISTS deliveries (
                    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                    member TEXT NOT NULL CHECK (member IN ('codex','claude','agy')),
                    delivered_at TEXT NOT NULL, PRIMARY KEY(message_id,member)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS cursor_frontiers (
                    member TEXT PRIMARY KEY CHECK (member IN ('codex','claude','agy')),
                    message_id INTEGER NOT NULL
                        CHECK(message_id BETWEEN 0 AND {MAX_MESSAGE_ID})
                ) WITHOUT ROWID;
                """
            )
            present = {
                row["name"] for row in connection.execute("PRAGMA table_info(members)")
            }
            for column in ("focus", "handoff"):
                if column not in present:
                    connection.execute(
                        f"ALTER TABLE members ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
            identity = os.path.normcase(str(self.common_dir))
            connection.execute(
                "INSERT OR IGNORE INTO metadata(key,value) "
                "VALUES('git_common_dir',?)",
                (identity,),
            )
            row = connection.execute(
                "SELECT value FROM metadata WHERE key='git_common_dir'"
            ).fetchone()
            recorded = row["value"] if row is not None else None
            if repository_binding(recorded, self.common_dir, self.path) == "moved":
                connection.execute(
                    "UPDATE metadata SET value=? WHERE key='git_common_dir'", (identity,)
                )
            high_water = connection.execute(
                "SELECT COALESCE(MAX(id),0) FROM messages"
            ).fetchone()[0]
            if high_water > MAX_MESSAGE_ID:
                raise TeamError("team store contains a non-portable message id")
            connection.execute(
                "INSERT INTO cursor_frontiers(member,message_id) "
                "SELECT member,MAX(message_id) FROM deliveries GROUP BY member "
                "ON CONFLICT(member) DO UPDATE SET message_id="
                "MAX(cursor_frontiers.message_id,excluded.message_id)"
            )

    def touch(
        self, member: str, instance_id: str, *,
        focus: str | None = None, handoff: str | None = None,
    ) -> None:
        """Record activity; a note passed as None is left as it was."""
        with self.session() as connection:
            self.record_activity(connection, member, instance_id, focus=focus, handoff=handoff)

    @staticmethod
    def record_activity(
        connection: sqlite3.Connection, member: str, instance_id: str, *,
        focus: str | None = None, handoff: str | None = None,
    ) -> None:
        """Upsert one member's activity row inside the caller's transaction."""
        connection.execute(
            """INSERT INTO members(name,instance_id,capabilities,last_seen,focus,handoff)
            VALUES(?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
            instance_id=excluded.instance_id, capabilities=excluded.capabilities,
            last_seen=excluded.last_seen,
            focus=COALESCE(?, members.focus), handoff=COALESCE(?, members.handoff)""",
            (
                member, instance_id, json.dumps(CAPABILITIES[member]), now(),
                focus or "", handoff or "", focus, handoff,
            ),
        )

    @staticmethod
    def message_view(connection: sqlite3.Connection, message_id: int) -> dict:
        bounded_int(message_id, "message id", 1, MAX_MESSAGE_ID)
        row = connection.execute(
            "SELECT id,idempotency_key,sender,recipient,body,reply_to,created_at "
            "FROM messages WHERE id=?", (message_id,),
        ).fetchone()
        if row is None:
            raise TeamError(f"message {message_id} does not exist")
        acknowledged = [item["member"] for item in connection.execute(
            "SELECT member FROM deliveries WHERE message_id=? ORDER BY member", (message_id,))]
        replies = [item["id"] for item in connection.execute(
            "SELECT id FROM messages WHERE reply_to=? ORDER BY id", (message_id,))]
        return {
            **dict(row), "acknowledged_by": acknowledged, "replies": replies,
            "grants_authority": False,
        }
