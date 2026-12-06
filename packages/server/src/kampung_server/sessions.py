"""Agent sessions: registration, revival, resolution and liveness."""

import enum
import re
import sqlite3
from datetime import datetime

from . import audit, db, guard, names
from .addressing import validate_name
from .clock import parse_ts, ts
from .errors import KampungError
from .ids import new_suffix
from .mailsignal import bumps
from .limits import (
    LIVE_WINDOW,
    MAX_AGENT_SESSION_ID_CHARS,
    MAX_BRANCH_CHARS,
    MAX_CLIENT_VERSION_CHARS,
    MAX_ACTIVITY_CHARS,
    MAX_CWD_CHARS,
    MAX_LIVE_SESSIONS_PER_MACHINE,
    MAX_LIVE_SESSIONS_PER_MAILBOX,
    MAX_MAILBOXES_PER_MACHINE,
    POLL_WINDOW,
)
from .secret_scan import scan
from .models import SESSION_SELECT, Machine, Session, load_session, session_from_row

CONNECTOR_AGENT = "claude-app"
CONNECTOR_ID_PREFIX = "connector:"
AGENTS = ("claude-code", "codex", "other", CONNECTOR_AGENT)
CONNECTOR_REPO = "claude"
CONNECTOR_CWD = "Claude app"
_CLIENT_VERSION = re.compile(r"[0-9A-Za-z.+-]+")


class Keep(enum.Enum):
    """A register call that did not mention the branch: keep what is stored."""

    KEEP = 0


def check_branch(value: str) -> str | None:
    """A reported git branch: "" means none now (stored as NULL)."""
    if value == "":
        return None
    if not _printable(value, MAX_BRANCH_CHARS):
        raise KampungError(
            "invalid_branch",
            f"branch must be up to {MAX_BRANCH_CHARS} printable characters.",
        )
    return value


def check_client_version(value: str) -> str:
    if len(value) > MAX_CLIENT_VERSION_CHARS or not _CLIENT_VERSION.fullmatch(value):
        raise KampungError(
            "invalid_client_version",
            f"client_version must be 1 to {MAX_CLIENT_VERSION_CHARS} letters, "
            "digits, dots, plus or minus signs.",
        )
    return value


def check_activity(text: str) -> str | None:
    """A session's latest step as its hook reported it: stripped; empty means
    none."""
    text = text.strip()
    if not text:
        return None
    if len(text) > MAX_ACTIVITY_CHARS or not text.isprintable():
        raise KampungError(
            "invalid_now",
            f"now is one line of up to {MAX_ACTIVITY_CHARS} printable characters.",
        )
    return text


def set_activity(
    conn: sqlite3.Connection, session_id: int, activity: str, now: datetime
) -> None:
    conn.execute(
        "UPDATE sessions SET activity = ?, activity_at = ? WHERE id = ?",
        (activity, ts(now), session_id),
    )


WAITING_FALLBACK = "a tool call"


def checked_waiting(value: object) -> str:
    """What a session says it waits on, as one clean line; anything unfit
    (not a string, blank, too long, multi-line, a secret) becomes the generic
    words, since the session is waiting either way."""
    if not isinstance(value, str):
        return WAITING_FALLBACK
    try:
        text = check_activity(value)
    except KampungError:
        return WAITING_FALLBACK
    if text is None or scan(text) is not None:
        return WAITING_FALLBACK
    return text


def set_waiting(
    conn: sqlite3.Connection, session_id: int, what: str, now: datetime
) -> None:
    """Note the session waits for approval; the start time of an earlier,
    still open wait is kept."""
    conn.execute(
        "UPDATE sessions SET waiting = ?, "
        "waiting_since = COALESCE(waiting_since, ?) WHERE id = ?",
        (what, ts(now), session_id),
    )


def clear_waiting(conn: sqlite3.Connection, session_id: int) -> None:
    conn.execute(
        "UPDATE sessions SET waiting = NULL, waiting_since = NULL WHERE id = ?",
        (session_id,),
    )


def set_branch(conn: sqlite3.Connection, session_id: int, branch: str | None) -> None:
    conn.execute("UPDATE sessions SET branch = ? WHERE id = ?", (branch, session_id))


@bumps
def register(
    conn: sqlite3.Connection,
    machine: Machine,
    now: datetime,
    *,
    agent: str,
    cwd: str,
    repo: str,
    hooks: bool,
    agent_session_id: str | None = None,
    suffix: str | None = None,
    background: bool = False,
    idle_wake: bool = False,
    branch: str | None | Keep = Keep.KEEP,
    client_version: str | None = None,
) -> Session:
    if agent not in AGENTS:
        raise KampungError(
            "invalid_agent", f"agent must be one of {', '.join(AGENTS)}."
        )
    validate_name("repo", repo)
    # cwd is shown to peers' agents, so it stays short and on one line.
    if not _printable(cwd, MAX_CWD_CHARS):
        raise KampungError(
            "invalid_cwd",
            f"cwd must be 1 to {MAX_CWD_CHARS} printable characters.",
        )
    if agent_session_id is not None and not _printable(
        agent_session_id, MAX_AGENT_SESSION_ID_CHARS
    ):
        raise KampungError(
            "invalid_agent_session",
            f"agent_session_id must be 1 to {MAX_AGENT_SESSION_ID_CHARS} "
            "printable characters.",
        )
    actor = f"machine:{machine.name}"
    session_id = _register(
        conn,
        machine,
        now,
        actor,
        agent,
        cwd,
        repo,
        hooks,
        agent_session_id,
        suffix,
        background,
        idle_wake,
        branch,
        client_version,
    )
    session = load_session(conn, session_id)
    assert session is not None
    return session


def _register(
    conn: sqlite3.Connection,
    machine: Machine,
    now: datetime,
    actor: str,
    agent: str,
    cwd: str,
    repo: str,
    hooks: bool,
    agent_session_id: str | None,
    suffix: str | None,
    background: bool,
    idle_wake: bool,
    branch: str | None | Keep = Keep.KEEP,
    client_version: str | None = None,
) -> int:
    with db.transaction(conn):
        existing = None
        if agent_session_id is not None:
            # Agent session ids are unique per machine, so another machine
            # using the same id is a different session, never this one.
            existing = _one(
                conn,
                "s.machine_id = ? AND s.agent_session_id = ?",
                (machine.id, agent_session_id),
            )
        if existing is None and suffix is not None:
            existing = _one(
                conn,
                "mb.machine_id = ? AND mb.repo = ? AND s.suffix = ?",
                (machine.id, repo, suffix),
            )
        if (
            existing is not None
            and existing.agent == CONNECTOR_AGENT
            and agent != CONNECTOR_AGENT
        ):
            # Only connector_session may revive the Claude app's session: its
            # sends skip the depth check, so a machine key must not get it.
            raise KampungError(
                "invalid_agent_session",
                "That session belongs to the Claude app connector.",
            )
        if existing is not None:
            if existing.ended_at is not None:
                # Its name may have been taken while it was ended: work it out
                # again (a -2 if so) before it counts as open.
                names.refresh(conn, existing.id, now)
            # A conversation can move between a window and the background,
            # and its client can gain or lose idle wake, so each registration
            # says what holds now.
            # The client version describes whoever registered last; the
            # branch is kept unless this call reports one.
            conn.execute(
                "UPDATE sessions SET ended_at = NULL, last_seen = ?, background = ?, "
                "idle_wake = ?, client_version = ? WHERE id = ?",
                (ts(now), int(background), int(idle_wake), client_version, existing.id),
            )
            if not isinstance(branch, Keep):
                set_branch(conn, existing.id, branch)
            if existing.ended_at is not None:
                # Picked up again after an end: likely new work, so the old
                # step would mislead.
                conn.execute(
                    "UPDATE sessions SET activity = NULL, activity_at = NULL, "
                    "waiting = NULL, waiting_since = NULL WHERE id = ?",
                    (existing.id,),
                )
            audit.record(
                conn,
                now,
                actor,
                "revive",
                {"session": existing.id, "mailbox": existing.mailbox}
                | ({"background": True} if background else {}),
            )
            session_id = existing.id
        else:
            session_id = _create(
                conn,
                machine,
                now,
                agent,
                cwd,
                repo,
                hooks,
                agent_session_id,
                background,
                idle_wake,
                None if isinstance(branch, Keep) else branch,
                client_version,
            )
            audit.record(
                conn,
                now,
                actor,
                "register",
                {"session": session_id, "mailbox": f"{machine.name}/{repo}"}
                | ({"background": True} if background else {}),
            )
    return session_id


def _printable(value: str, limit: int) -> bool:
    return 0 < len(value) <= limit and value.isprintable()


def _one(
    conn: sqlite3.Connection, where: str, params: tuple[object, ...]
) -> Session | None:
    row = conn.execute(f"{SESSION_SELECT} WHERE {where}", params).fetchone()
    return session_from_row(row) if row else None


def _create(
    conn: sqlite3.Connection,
    machine: Machine,
    now: datetime,
    agent: str,
    cwd: str,
    repo: str,
    hooks: bool,
    agent_session_id: str | None,
    background: bool = False,
    idle_wake: bool = False,
    branch: str | None = None,
    client_version: str | None = None,
) -> int:
    row = conn.execute(
        "SELECT id FROM mailboxes WHERE machine_id = ? AND repo = ?",
        (machine.id, repo),
    ).fetchone()
    if row is not None:
        mailbox_id = row[0]
    else:
        mailboxes = conn.execute(
            "SELECT count(*) FROM mailboxes WHERE machine_id = ?", (machine.id,)
        ).fetchone()[0]
        if mailboxes >= MAX_MAILBOXES_PER_MACHINE:
            raise KampungError(
                "too_many_mailboxes",
                f"A machine may have at most {MAX_MAILBOXES_PER_MACHINE} mailboxes.",
            )
        cur = conn.execute(
            "INSERT INTO mailboxes (machine_id, repo, created_at) VALUES (?, ?, ?)",
            (machine.id, repo, ts(now)),
        )
        mailbox_id = cur.lastrowid
    live_here, live_total = conn.execute(
        "SELECT coalesce(sum(s.mailbox_id = ?), 0), count(*) FROM sessions s "
        "JOIN mailboxes mb ON mb.id = s.mailbox_id "
        "WHERE mb.machine_id = ? AND s.ended_at IS NULL",
        (mailbox_id, machine.id),
    ).fetchone()
    if live_here >= MAX_LIVE_SESSIONS_PER_MAILBOX:
        raise KampungError(
            "too_many_sessions",
            f"{machine.name}/{repo} already has {live_here} live sessions; "
            "end some first.",
        )
    if live_total >= MAX_LIVE_SESSIONS_PER_MACHINE:
        raise KampungError(
            "too_many_sessions",
            f"{machine.name} already has {live_total} live sessions; "
            "end some first.",
        )
    taken = {
        r[0]
        for r in conn.execute(
            "SELECT suffix FROM sessions WHERE mailbox_id = ?", (mailbox_id,)
        )
    }
    cur = conn.execute(
        "INSERT INTO sessions (mailbox_id, machine_id, suffix, agent, "
        "agent_session_id, hooks, cwd, started_at, last_seen, background, "
        "idle_wake, branch, client_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            mailbox_id,
            machine.id,
            new_suffix(taken),
            agent,
            agent_session_id,
            int(hooks),
            cwd,
            ts(now),
            ts(now),
            int(background),
            int(idle_wake),
            branch,
            client_version,
        ),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def connector_session(
    conn: sqlite3.Connection, machine: Machine, now: datetime
) -> Session:
    """The one session a Claude app token acts as: `<machine>/claude`, created
    on first use and revived after the sweep ends it."""
    agent_session_id = f"{CONNECTOR_ID_PREFIX}{machine.id}"
    existing = _one(
        conn,
        "s.machine_id = ? AND s.agent_session_id = ?",
        (machine.id, agent_session_id),
    )
    if existing is not None and existing.agent != CONNECTOR_AGENT:
        # Registered through the hook API before that was refused: release
        # the id rather than adopt a session the connector did not make.
        conn.execute(
            "UPDATE sessions SET agent_session_id = NULL WHERE id = ?", (existing.id,)
        )
        existing = None
    if existing is not None and existing.ended_at is None:
        conn.execute(
            "UPDATE sessions SET last_seen = ? WHERE id = ?", (ts(now), existing.id)
        )
        refreshed = load_session(conn, existing.id)
        assert refreshed is not None
        return refreshed
    return register(
        conn,
        machine,
        now,
        agent=CONNECTOR_AGENT,
        cwd=CONNECTOR_CWD,
        repo=CONNECTOR_REPO,
        hooks=False,
        agent_session_id=agent_session_id,
    )


def resolve(
    conn: sqlite3.Connection, machine: Machine, session_id: int, now: datetime
) -> Session:
    session = load_session(conn, session_id)
    if session is None or not usable_by(session, machine):
        raise KampungError("unknown_session", "No such session; register again.")
    if session.ended_at is not None:
        raise KampungError("session_ended", "Re-read your session file or re-register.")
    conn.execute(
        "UPDATE sessions SET last_seen = ? WHERE id = ?", (ts(now), session_id)
    )
    refreshed = load_session(conn, session_id)
    assert refreshed is not None
    return refreshed


def usable_by(session: Session, machine: Machine) -> bool:
    """Whether a machine key may act as this session. Another machine's
    session, and the machine's own Claude app session (which the connector
    reaches through connector_session), look the same as a missing one, so
    guessed ids reveal nothing and leave no audit row to fill the disk."""
    return session.machine_id == machine.id and session.agent != CONNECTOR_AGENT


def human_turn(conn: sqlite3.Connection, session: Session, now: datetime) -> int:
    """Someone typed in this session: note it, and refill its mailbox's wake
    budgets. Returns the pair rows cleared."""
    conn.execute(
        "UPDATE sessions SET typed_at = ?, waiting = NULL, waiting_since = NULL "
        "WHERE id = ?",
        (ts(now), session.id),
    )
    return guard.refill_mailbox(conn, session.mailbox_id)


@bumps
def end(conn: sqlite3.Connection, session_id: int, now: datetime) -> None:
    conn.execute(
        "UPDATE sessions SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
        (ts(now), session_id),
    )


def is_live(session: Session, now: datetime) -> bool:
    return parse_ts(session.last_seen) >= now - LIVE_WINDOW


# For a query whose sessions table is aliased `s`, with :poll bound to
# ts(now - POLL_WINDOW): an idle-wake session that has stopped polling.
STALE_POLLER_SQL = "(s.idle_wake = 1 AND s.last_seen < :poll)"


def reachable(session: Session, now: datetime) -> bool | None:
    """Whether a session can be woken now. Only an idle-wake session polls on
    a timer, so only it can say no; for any other session (Codex, the Claude
    app, older clients) and for an ended one the answer is unknown."""
    if session.ended_at is not None or not session.idle_wake:
        return None
    return parse_ts(session.last_seen) >= now - POLL_WINDOW
