"""send tells the sender when every live target waits for its user's approval."""

import sqlite3
from pathlib import Path

from kampung_server import guard, sessions
from kampung_server.guard import GuardSettings
from kampung_server.mail import send
from server_testlib import FakeClock, MakeSession

G = GuardSettings()
DOCS = Path(__file__).resolve().parents[3] / "docs" / "tool-reference.md"


def test_send_to_a_waiting_session_says_so(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a = make_session("laptop", "api")
    t = make_session("desktop", "blog")
    sessions.set_waiting(conn, t.id, "Deploy staging", clock.now())
    clock.advance(minutes=6)
    r = send(conn, a, "desktop/blog", "x", None, clock.now())
    assert r.wake is True and r.note == "waiting_for_approval"
    assert r.hint and "Deploy staging" in r.hint
    assert "6 min" in r.hint and "tell your user" in r.hint
    assert "has not finished it" in r.hint and "if it was approved" in r.hint


def test_waiting_hint_quotes_the_text(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a = make_session("laptop", "api")
    t = make_session("desktop", "blog")
    sessions.set_waiting(conn, t.id, 'Run "rm") now', clock.now())
    r = send(conn, a, "desktop/blog", "x", None, clock.now())
    assert r.hint and '("Run \\"rm\\") now")' in r.hint


def test_waiting_hint_keeps_the_budget_hint(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a = make_session("laptop", "api")
    t = make_session("desktop", "blog")
    for _ in range(G.pair_size - 3):
        send(conn, a, "desktop/blog", "x", None, clock.now())
    sessions.set_waiting(conn, t.id, "Edit file", clock.now())
    r = send(conn, a, "desktop/blog", "y", None, clock.now())
    assert r.note == "waiting_for_approval" and r.hint
    assert "Edit file" in r.hint and "2 quick wakes left" in r.hint
    assert r.hint.index("Edit file") < r.hint.index("quick wakes left")


def test_no_note_when_one_target_is_working(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a = make_session("laptop", "api")
    t = make_session("desktop", "blog")
    make_session("desktop", "blog")
    sessions.set_waiting(conn, t.id, "Deploy staging", clock.now())
    assert send(conn, a, "desktop/blog", "x", None, clock.now()).note is None


def test_targeted_send_to_the_waiting_session_says_so(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a = make_session("laptop", "api")
    t = make_session("desktop", "blog")
    make_session("desktop", "blog")
    sessions.set_waiting(conn, t.id, "Run rm", clock.now())
    r = send(conn, a, t.address, "x", None, clock.now())
    assert r.note == "waiting_for_approval"


def test_waiting_beats_background(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a = make_session("laptop", "api")
    t = make_session("desktop", "blog", background=True)
    sessions.set_waiting(conn, t.id, "Edit file", clock.now())
    r = send(conn, a, "desktop/blog", "x", None, clock.now())
    assert r.note == "waiting_for_approval"


def test_unreachable_beats_waiting(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    t = make_session("desktop", "blog", idle_wake=True)
    sessions.set_waiting(conn, t.id, "Edit file", clock.now())
    clock.advance(minutes=6)
    a = make_session("laptop", "api")
    r = send(conn, a, "desktop/blog", "x", None, clock.now())
    assert r.note == "unreachable"


def test_fyi_to_a_waiting_session_has_no_waiting_note(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a = make_session("laptop", "api")
    t = make_session("desktop", "blog")
    sessions.set_waiting(conn, t.id, "Edit file", clock.now())
    r = send(conn, a, "desktop/blog", "x", None, clock.now(), mode="fyi")
    assert r.wake is False and r.reason == "fyi" and r.note is None


def test_wake_spend_is_unchanged(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a = make_session("laptop", "api")
    t = make_session("desktop", "blog")
    send(conn, a, "desktop/blog", "x", None, clock.now())
    working = (
        guard.pair_left(conn, a.mailbox_id, t.mailbox_id, clock.now(), G),
        guard.mailbox_left(conn, a.mailbox_id, G),
    )
    sessions.set_waiting(conn, t.id, "Edit file", clock.now())
    r = send(conn, a, "desktop/blog", "y", None, clock.now())
    assert r.note == "waiting_for_approval"
    after = (
        guard.pair_left(conn, a.mailbox_id, t.mailbox_id, clock.now(), G),
        guard.mailbox_left(conn, a.mailbox_id, G),
    )
    assert after == (working[0] - 1, working[1] - 1)


def test_tool_reference_documents_waiting() -> None:
    text = DOCS.read_text()
    assert "waiting_for_approval" in text and "waiting_since" in text
