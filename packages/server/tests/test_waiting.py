"""A session waiting for the owner's approval: stored, cleared, shown."""

import sqlite3

from kampung_server import db, mail, sessions
from kampung_server.clock import ts
from kampung_server.models import load_machine, load_session
from server_testlib import FakeClock, MakeSession


def _waiting(
    conn: sqlite3.Connection, session_id: int
) -> tuple[str | None, str | None]:
    s = load_session(conn, session_id)
    assert s is not None
    return s.waiting, s.waiting_since


def test_set_waiting_stamps_since_and_a_second_set_keeps_it(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    s = make_session("laptop", "api")
    t0 = clock.now()
    sessions.set_waiting(conn, s.id, "Deploy staging", t0)
    clock.advance(minutes=3)
    sessions.set_waiting(conn, s.id, "Run migrations", clock.now())
    assert _waiting(conn, s.id) == ("Run migrations", ts(t0))


def test_clear_waiting_nulls_both(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    s = make_session("laptop", "api")
    sessions.set_waiting(conn, s.id, "Deploy staging", clock.now())
    sessions.clear_waiting(conn, s.id)
    assert _waiting(conn, s.id) == (None, None)


def test_checked_waiting_falls_back() -> None:
    fallback = sessions.WAITING_FALLBACK
    assert fallback == "a tool call"
    secret = "ghp_" + "a" * 36
    for bad in ("two\nlines", "x" * 81, "  ", 123, None, secret):
        assert sessions.checked_waiting(bad) == fallback
    assert sessions.checked_waiting(" Deploy ") == "Deploy"


def test_human_turn_clears_waiting(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    s = make_session("laptop", "api")
    sessions.set_waiting(conn, s.id, "Deploy staging", clock.now())
    sessions.human_turn(conn, s, clock.now())
    assert _waiting(conn, s.id) == (None, None)


def test_set_activity_keeps_waiting(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    s = make_session("laptop", "api")
    sessions.set_waiting(conn, s.id, "Deploy staging", clock.now())
    sessions.set_activity(conn, s.id, "Run the tests", clock.now())
    assert _waiting(conn, s.id)[0] == "Deploy staging"


def test_revive_of_an_ended_session_clears_waiting(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    s = make_session("laptop", "api", agent_session_id="cc-1")
    sessions.set_waiting(conn, s.id, "Deploy staging", clock.now())
    make_session("laptop", "api", agent_session_id="cc-1")
    assert _waiting(conn, s.id)[0] == "Deploy staging"  # live: kept
    sessions.end(conn, s.id, clock.now())
    revived = make_session("laptop", "api", agent_session_id="cc-1")
    assert revived.id == s.id and _waiting(conn, s.id) == (None, None)


def test_list_peers_shows_waiting_and_how_long(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    s = make_session("laptop", "api")
    make_session("laptop", "blog")
    sessions.set_waiting(conn, s.id, "Deploy staging", clock.now())
    clock.advance(minutes=6)
    me = load_machine(conn, "laptop")
    assert me is not None
    peers = {p["mailbox"]: p for p in mail.list_peers(conn, me, clock.now())}
    api = peers["laptop/api"]["sessions"][0]  # type: ignore[index]
    assert api["waiting"] == "Deploy staging"
    assert api["waiting_since"] == "6 min ago"
    blog = peers["laptop/blog"]["sessions"][0]  # type: ignore[index]
    assert blog["waiting"] is None and blog["waiting_since"] is None


def test_label_includes_waiting(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    s = make_session("laptop", "api")
    sessions.set_waiting(conn, s.id, "Deploy staging", clock.now())
    row = conn.execute(
        "SELECT s.name, s.branch, s.activity, s.waiting FROM sessions s "
        "WHERE s.id = ?",
        (s.id,),
    ).fetchone()
    assert 'waiting "Deploy staging"' in mail._label(row)


def test_migrate_14_to_15(tmp_path: object) -> None:
    from importlib import resources
    from pathlib import Path

    assert isinstance(tmp_path, Path)
    old = db.connect(tmp_path / "old.db")
    v1 = resources.files("kampung_server").joinpath("schema.sql").read_text()
    for statement in db._statements(v1):
        old.execute(statement)
    for target in range(2, 15):
        for statement in db._statements(db._script(target)):
            old.execute(statement)
    old.execute("PRAGMA user_version=14")
    db.migrate(old)
    cols = {r[1] for r in old.execute("PRAGMA table_info(sessions)")}
    assert {"waiting", "waiting_since"} <= cols
