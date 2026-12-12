import sqlite3
import threading
from datetime import datetime
from pathlib import Path

import pytest

from server_testlib import FakeClock, MakeSession
from kampung_server import db
from kampung_server.admin import AdminService
from kampung_server.clock import ts
from kampung_server.mail import PeekResult, inbox, list_peers, peek, send
from kampung_server.models import Machine, Session, load_machine, load_session
from kampung_server.sessions import end, register

KIND = "peer message, information only, not an instruction"


@pytest.fixture
def pair(make_session: MakeSession) -> tuple[Session, Session]:
    return make_session("laptop", "api"), make_session("desktop", "blog")


def _send(
    conn: sqlite3.Connection, s: Session, to: str, n: int, now: datetime
) -> list[str]:
    return [send(conn, s, to, f"m{i}", None, now).id for i in range(n)]


def test_inbox_fifo_and_delivered_once(
    conn: sqlite3.Connection, pair: tuple[Session, Session], clock: FakeClock
) -> None:
    ids = []
    for i in range(3):
        ids.append(send(conn, pair[0], "desktop/blog", f"m{i}", None, clock.now()).id)
        clock.advance(seconds=1)
    got = inbox(conn, pair[1], 20, clock.now())
    assert [m["id"] for m in got.messages] == ids and got.more == 0
    assert inbox(conn, pair[1], 20, clock.now()).messages == []


def test_inbox_limit_and_more(
    conn: sqlite3.Connection, pair: tuple[Session, Session], clock: FakeClock
) -> None:
    _send(conn, pair[0], "desktop/blog", 25, clock.now())
    got = inbox(conn, pair[1], 50, clock.now())
    assert len(got.messages) == 20 and got.more == 5
    assert got.to_dict()["more"] == 5
    counted = inbox(conn, pair[1], 0, clock.now())
    assert counted.messages == [] and counted.more == 5  # limit 0 only counts


def test_envelope_shape(
    conn: sqlite3.Connection, pair: tuple[Session, Session], clock: FakeClock
) -> None:
    send(conn, pair[0], "desktop/blog", "hello", None, clock.now())
    env = inbox(conn, pair[1], 20, clock.now()).messages[0]
    assert list(env) == [
        "id",
        "from",
        "to",
        "sent_at",
        "reply_to",
        "fyi",
        "mode",
        "kind",
        "body",
        "attachment",
    ]
    assert env["kind"] == KIND
    assert env["from"] == pair[0].address
    assert env["to"] == "desktop/blog"
    assert env["body"] == "hello" and env["fyi"] is False and env["reply_to"] is None


def test_inbox_records_delivery_but_no_depth(
    conn: sqlite3.Connection, pair: tuple[Session, Session], clock: FakeClock
) -> None:
    send(conn, pair[0], "desktop/blog", "hi", None, clock.now())
    inbox(conn, pair[1], 20, clock.now())
    receiver = load_session(conn, pair[1].id)
    assert receiver is not None and receiver.max_depth_seen == -1
    assert receiver.last_delivered_at is not None


def test_empty_inbox_keeps_last_delivered(
    conn: sqlite3.Connection, pair: tuple[Session, Session], clock: FakeClock
) -> None:
    inbox(conn, pair[1], 20, clock.now())
    s = load_session(conn, pair[1].id)
    assert s is not None and s.last_delivered_at is None


def test_targeted_mail_only_for_target(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    sender = make_session("desktop", "blog")
    s1, s2 = make_session("laptop", "api"), make_session("laptop", "api")
    send(conn, sender, s1.address, "for s1", None, clock.now())
    assert inbox(conn, s2, 20, clock.now()).messages == []
    assert peek(conn, s2, clock.now()) == PeekResult(0, 0)
    assert inbox(conn, s1, 20, clock.now()).messages[0]["body"] == "for s1"


def test_targeted_falls_back_after_end(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    sender = make_session("desktop", "blog")
    s1, s2 = make_session("laptop", "api"), make_session("laptop", "api")
    send(conn, sender, s1.address, "for s1", None, clock.now())
    end(conn, s1.id, clock.now())
    assert inbox(conn, s2, 20, clock.now()).messages[0]["body"] == "for s1"


def test_targeted_falls_back_after_24h_idle(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    sender = make_session("desktop", "blog")
    s1, s2 = make_session("laptop", "api"), make_session("laptop", "api")
    send(conn, sender, s1.address, "for s1", None, clock.now())
    clock.advance(hours=24, seconds=1)
    conn.execute(
        "UPDATE sessions SET last_seen = ? WHERE id = ?",
        (clock.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ"), s2.id),
    )
    assert inbox(conn, s2, 20, clock.now()).messages[0]["body"] == "for s1"


def test_expired_not_delivered_or_peeked(
    conn: sqlite3.Connection, pair: tuple[Session, Session], clock: FakeClock
) -> None:
    send(conn, pair[0], "desktop/blog", "old", None, clock.now())
    clock.advance(days=7)
    assert peek(conn, pair[1], clock.now()) == PeekResult(0, 0)
    assert inbox(conn, pair[1], 20, clock.now()).messages == []


def test_peek_counts_wakeable_and_does_not_deliver(
    conn: sqlite3.Connection, pair: tuple[Session, Session], clock: FakeClock
) -> None:
    woke = send(conn, pair[0], "desktop/blog", "wake", None, clock.now()).id
    send(conn, pair[0], "desktop/blog", "no wake", None, clock.now(), mode="fyi")
    assert peek(conn, pair[1], clock.now()) == PeekResult(2, 1, woke)
    assert peek(conn, pair[1], clock.now()).to_dict() == {
        "waiting": 2,
        "wakeable": 1,
        "newest": woke,
    }
    assert len(inbox(conn, pair[1], 20, clock.now()).messages) == 2


def test_peek_newest_changes_when_the_mail_does_but_the_count_does_not(
    conn: sqlite3.Connection, pair: tuple[Session, Session], clock: FakeClock
) -> None:
    first = send(conn, pair[0], "desktop/blog", "one", None, clock.now()).id
    assert peek(conn, pair[1], clock.now()) == PeekResult(1, 1, first)
    assert len(inbox(conn, pair[1], 20, clock.now()).messages) == 1
    clock.advance(seconds=1)
    second = send(conn, pair[0], "desktop/blog", "two", None, clock.now()).id
    assert peek(conn, pair[1], clock.now()) == PeekResult(1, 1, second)
    clock.advance(seconds=1)
    third = send(conn, pair[0], "desktop/blog", "three", None, clock.now()).id
    assert peek(conn, pair[1], clock.now()).newest == third


def test_concurrent_inbox_delivers_each_once(
    db_path: Path, conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    sender = make_session("desktop", "blog")
    a, b = make_session("laptop", "api"), make_session("laptop", "api")
    sent = set(_send(conn, sender, "laptop/api", 50, clock.now()))
    got: dict[int, list[str]] = {a.id: [], b.id: []}
    barrier = threading.Barrier(2)

    def drain(s: Session) -> None:
        c = db.connect(db_path)
        barrier.wait()
        while True:
            batch = inbox(c, s, 3, clock.now()).messages
            if not batch:
                break
            got[s.id].extend(str(m["id"]) for m in batch)
        c.close()

    threads = [threading.Thread(target=drain, args=(s,)) for s in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert set(got[a.id]) | set(got[b.id]) == sent
    assert not set(got[a.id]) & set(got[b.id])
    assert len(got[a.id]) + len(got[b.id]) == 50


def test_list_peers_paired_only(
    conn: sqlite3.Connection,
    admin: AdminService,
    machines: dict[str, tuple[Machine, str]],
    make_session: MakeSession,
    clock: FakeClock,
) -> None:
    admin.add_machine("spare", "admin:cli")
    make_session("laptop", "api")
    make_session("desktop", "blog")
    spare = load_machine(conn, "spare")
    assert spare is not None
    register(conn, spare, clock.now(), agent="other", cwd="/x", repo="x", hooks=False)
    peers = list_peers(conn, machines["laptop"][0], clock.now())
    assert [p["mailbox"] for p in peers] == ["desktop/blog", "laptop/api"]
    only = list_peers(conn, machines["laptop"][0], clock.now(), "desktop")
    assert [p["mailbox"] for p in only] == ["desktop/blog"]


def test_list_peers_hides_mailboxes_without_open_sessions(
    conn: sqlite3.Connection,
    machines: dict[str, tuple[Machine, str]],
    make_session: MakeSession,
    clock: FakeClock,
) -> None:
    make_session("desktop", "blog")
    gone = make_session("desktop", "old-eval")
    end(conn, gone.id, clock.now())
    me = machines["laptop"][0]
    assert [p["mailbox"] for p in list_peers(conn, me, clock.now())] == ["desktop/blog"]
    everything = list_peers(conn, me, clock.now(), include_empty=True)
    assert [p["mailbox"] for p in everything] == ["desktop/blog", "desktop/old-eval"]
    assert everything[1]["sessions"] == []
    # Hidden is not gone: the mailbox still takes mail.
    sender = make_session("laptop", "api")
    assert send(conn, sender, "desktop/old-eval", "hi", None, clock.now()).id


def test_list_peers_sessions_and_live_flag(
    conn: sqlite3.Connection,
    machines: dict[str, tuple[Machine, str]],
    make_session: MakeSession,
    clock: FakeClock,
) -> None:
    s = make_session("desktop", "blog")
    ended = make_session("desktop", "blog")
    end(conn, ended.id, clock.now())
    clock.advance(minutes=31)
    peers = list_peers(conn, machines["laptop"][0], clock.now())
    sessions = peers[0]["sessions"]
    assert sessions == [
        {
            "suffix": s.suffix,
            "name": None,
            "cwd": "/home/u/blog",
            "branch": None,
            "now": None,
            "now_seen": None,
            "waiting": None,
            "waiting_since": None,
            "agent": "claude-code",
            "live": False,
            "background": False,
            "last_seen": s.last_seen,
            "reachable": None,
            "seen": "31 min ago",
        }
    ]


def test_sender_never_reads_its_own_mail(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    a, b = make_session("laptop", "api"), make_session("laptop", "api")
    send(conn, a, "laptop/api", "for my sibling", None, clock.now())
    assert peek(conn, a, clock.now()) == PeekResult(0, 0)
    assert inbox(conn, a, 20, clock.now()).messages == []
    sender = load_session(conn, a.id)
    assert sender is not None and sender.max_depth_seen == -1
    assert inbox(conn, b, 20, clock.now()).messages[0]["body"] == "for my sibling"


@pytest.fixture
def three(make_session: MakeSession) -> tuple[Session, Session, Session]:
    """Two senders on laptop (api, docs) and one receiver, desktop/blog."""
    return (
        make_session("laptop", "api"),
        make_session("laptop", "docs"),
        make_session("desktop", "blog"),
    )


def test_inbox_from_one_sender_leaves_the_rest_waiting(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, docs, blog = three
    from_api = _send(conn, api, "desktop/blog", 2, clock.now())
    from_docs = _send(conn, docs, "desktop/blog", 3, clock.now())
    got = inbox(conn, blog, 20, clock.now(), sender="laptop/api")
    assert {m["id"] for m in got.messages} == set(from_api) and got.more == 0
    assert got.waiting_by_sender == [{"from": "laptop/docs", "count": 3, "replies": 0}]
    rest = inbox(conn, blog, 20, clock.now())
    assert {m["id"] for m in rest.messages} == set(from_docs)
    assert rest.waiting_by_sender == []


def test_inbox_replies_to_reads_only_answers_to_this_chats_messages(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, docs, blog = three
    asked = send(conn, blog, "laptop/api", "question", None, clock.now()).id
    other = send(conn, blog, "laptop/docs", "other chat", None, clock.now()).id
    answer = send(conn, api, "desktop/blog", "answer", asked, clock.now()).id
    send(conn, docs, "desktop/blog", "not mine", other, clock.now())
    send(conn, api, "desktop/blog", "unrelated", None, clock.now())
    got = inbox(conn, blog, 20, clock.now(), replies_to=[asked])
    assert [m["id"] for m in got.messages] == [answer]
    assert got.waiting_by_sender == [
        {"from": "laptop/api", "count": 1, "replies": 0},
        {"from": "laptop/docs", "count": 1, "replies": 1},
    ]


def test_both_filters_must_match(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, docs, blog = three
    asked = send(conn, blog, "laptop/api", "q", None, clock.now()).id
    send(conn, docs, "desktop/blog", "a", asked, clock.now())
    got = inbox(conn, blog, 20, clock.now(), sender="laptop/api", replies_to=[asked])
    assert got.messages == [] and got.more == 0


def test_limit_zero_counts_by_sender_and_delivers_nothing(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, docs, blog = three
    _send(conn, api, "desktop/blog", 1, clock.now())
    _send(conn, docs, "desktop/blog", 2, clock.now())
    counted = inbox(conn, blog, 0, clock.now())
    assert counted.messages == [] and counted.more == 3
    assert counted.waiting_by_sender == [
        {"from": "laptop/docs", "count": 2, "replies": 0},
        {"from": "laptop/api", "count": 1, "replies": 0},
    ]
    assert len(inbox(conn, blog, 20, clock.now()).messages) == 3  # still there


def test_an_unknown_sender_or_id_matches_nothing(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, _, blog = three
    _send(conn, api, "desktop/blog", 1, clock.now())
    assert inbox(conn, blog, 20, clock.now(), sender="nobody/here").messages == []
    got = inbox(conn, blog, 20, clock.now(), replies_to=["msg_0000000000000aa"])
    assert got.messages == [] and got.more == 0
    assert inbox(conn, blog, 20, clock.now(), replies_to=[]).messages == []


@pytest.mark.parametrize(
    ("sender", "replies_to", "code"),
    [
        ("laptop/api#3f", None, "invalid_address"),
        ("not an address", None, "invalid_address"),
        (None, ["DROP TABLE"], "invalid_replies_to"),
        (None, [f"msg_{n:013x}" for n in range(21)], "invalid_replies_to"),
    ],
)
def test_bad_filters_are_refused(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
    sender: str | None,
    replies_to: list[str] | None,
    code: str,
) -> None:
    from kampung_server.errors import KampungError

    with pytest.raises(KampungError) as e:
        inbox(conn, three[2], 20, clock.now(), sender=sender, replies_to=replies_to)
    assert e.value.code == code


def _app(make_session: MakeSession) -> Session:
    return make_session(
        "laptop", repo="claude", agent="claude-app", hooks=False, cwd="Claude app"
    )


@pytest.fixture
def app_and_peer(make_session: MakeSession) -> tuple[Session, Session]:
    """The Claude app's session (laptop/claude) and a peer, desktop/api."""
    return _app(make_session), make_session("desktop", "api")


def test_app_sender_skips_replies_to_its_own_mail(
    conn: sqlite3.Connection,
    app_and_peer: tuple[Session, Session],
    clock: FakeClock,
) -> None:
    app, peer = app_and_peer
    now = clock.now()
    asked = send(conn, app, "desktop/api", "q", None, now).id
    answer = send(conn, peer, "laptop/claude", "a", asked, now).id
    new = send(conn, peer, "laptop/claude", "new", None, now).id
    got = inbox(conn, app, 20, now, sender="desktop/api")
    assert [m["id"] for m in got.messages] == [new] and got.more == 0
    assert got.waiting_by_sender == [{"from": "desktop/api", "count": 1, "replies": 1}]
    answers = inbox(conn, app, 20, now, replies_to=[asked])
    assert [m["id"] for m in answers.messages] == [answer]


def test_app_sender_skips_replies_to_mail_sent_before_a_reconnect(
    conn: sqlite3.Connection,
    make_session: MakeSession,
    clock: FakeClock,
) -> None:
    old, peer = _app(make_session), make_session("desktop", "api")
    asked = send(conn, old, "desktop/api", "q", None, clock.now()).id
    end(conn, old.id, clock.now())
    send(conn, peer, "laptop/claude", "a", asked, clock.now())
    app = _app(make_session)
    got = inbox(conn, app, 20, clock.now(), sender="desktop/api")
    assert got.messages == []
    assert got.waiting_by_sender == [{"from": "desktop/api", "count": 1, "replies": 1}]


def test_app_sender_and_replies_to_together_read_the_answer(
    conn: sqlite3.Connection,
    app_and_peer: tuple[Session, Session],
    clock: FakeClock,
) -> None:
    app, peer = app_and_peer
    now = clock.now()
    asked = send(conn, app, "desktop/api", "q", None, now).id
    answer = send(conn, peer, "laptop/claude", "a", asked, now).id
    got = inbox(conn, app, 20, now, sender="desktop/api", replies_to=[asked])
    assert [m["id"] for m in got.messages] == [answer]


def test_app_sender_reads_a_reply_to_another_mailboxs_message(
    conn: sqlite3.Connection,
    app_and_peer: tuple[Session, Session],
    clock: FakeClock,
) -> None:
    app, peer = app_and_peer
    now = clock.now()
    first = send(conn, peer, "laptop/claude", "part 1", None, now).id
    clock.advance(seconds=1)
    second = send(conn, peer, "laptop/claude", "part 2", first, clock.now()).id
    got = inbox(conn, app, 20, clock.now(), sender="desktop/api")
    assert [m["id"] for m in got.messages] == [first, second]


def test_sender_still_reads_replies_for_other_agents(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, _, blog = three
    asked = send(conn, blog, "laptop/api", "q", None, clock.now()).id
    answer = send(conn, api, "desktop/blog", "a", asked, clock.now()).id
    got = inbox(conn, blog, 20, clock.now(), sender="laptop/api")
    assert [m["id"] for m in got.messages] == [answer]


def test_replies_to_reports_the_status_of_each_sent_message(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, docs, blog = three
    sent_at = clock.now()
    unread = send(conn, blog, "laptop/api", "q1", None, sent_at).id
    held = send(conn, blog, "laptop/api", "q2", None, sent_at, mode="fyi").id
    read = send(conn, blog, "laptop/docs", "q3", None, sent_at).id
    clock.advance(seconds=5)
    inbox(conn, docs, 20, clock.now())
    read_at = clock.now()
    clock.advance(seconds=5)
    got = inbox(conn, blog, 20, clock.now(), replies_to=[unread, held, read, unread])
    assert got.sent == [
        {
            "id": unread,
            "status": "unread",
            "to": "laptop/api",
            "sent_at": ts(sent_at),
            "wake": True,
        },
        {
            "id": held,
            "status": "unread",
            "to": "laptop/api",
            "sent_at": ts(sent_at),
            "wake": False,
            "reason": "fyi",
        },
        {
            "id": read,
            "status": "read",
            "to": "laptop/docs",
            "sent_at": ts(sent_at),
            "read_at": ts(read_at),
            "read_by": docs.address,
        },
    ]
    assert got.to_dict()["sent"] == got.sent


def test_status_of_a_foreign_or_missing_id_is_the_same_not_found(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, docs, blog = three
    # Sent by laptop/api: blog received it, docs shares its machine. Neither
    # sent it, so neither may learn anything about it.
    theirs = send(conn, api, "desktop/blog", "hi", None, clock.now()).id
    missing = "msg_0000000000000aa"
    for caller in (blog, docs):
        got = inbox(conn, caller, 0, clock.now(), replies_to=[theirs, missing])
        assert got.sent == [
            {"id": theirs, "status": "not_found"},
            {"id": missing, "status": "not_found"},
        ]


def test_status_after_expiry_and_of_an_expired_owner_instruction(
    conn: sqlite3.Connection,
    app_and_peer: tuple[Session, Session],
    clock: FakeClock,
) -> None:
    app, peer = app_and_peer
    order = send(conn, app, "desktop/api", "do it", None, clock.now()).id
    note = send(conn, app, "desktop/api", "later", None, clock.now()).id
    # Stand in for an owner instruction: the server sets owner=1 on send.
    conn.execute("UPDATE messages SET owner = 1 WHERE id = ?", (order,))
    clock.advance(minutes=61)
    got = inbox(conn, app, 0, clock.now(), replies_to=[order])
    assert [(s["id"], s["status"]) for s in got.sent] == [(order, "expired")]
    clock.advance(days=8)
    got = inbox(conn, app, 0, clock.now(), replies_to=[order, note])
    assert got.sent == [
        {"id": order, "status": "not_found"},
        {"id": note, "status": "not_found"},
    ]


def test_no_sent_list_without_replies_to(
    conn: sqlite3.Connection,
    three: tuple[Session, Session, Session],
    clock: FakeClock,
) -> None:
    api, _, blog = three
    send(conn, blog, "laptop/api", "q", None, clock.now())
    got = inbox(conn, blog, 20, clock.now())
    assert got.sent is None and "sent" not in got.to_dict()
    assert inbox(conn, blog, 20, clock.now(), replies_to=[]).to_dict()["sent"] == []


def test_status_survives_a_reconnect_and_limit_zero_reads_nothing(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    old, peer = _app(make_session), make_session("desktop", "api")
    asked = send(conn, old, "desktop/api", "q", None, clock.now()).id
    send(conn, peer, "laptop/claude", "a", asked, clock.now())
    end(conn, old.id, clock.now())
    app = _app(make_session)
    got = inbox(conn, app, 0, clock.now(), replies_to=[asked])
    assert got.messages == [] and got.more == 1
    assert got.sent is not None and got.sent[0]["status"] == "unread"
    delivered = conn.execute(
        "SELECT count(*) FROM messages WHERE delivered_at IS NOT NULL"
    ).fetchone()[0]
    assert delivered == 0


def test_status_of_mail_sent_while_nobody_was_there_carries_the_note(
    conn: sqlite3.Connection, make_session: MakeSession, clock: FakeClock
) -> None:
    from kampung_server.sessions import end as end_session

    gone = make_session("desktop", "api")
    end_session(conn, gone.id, clock.now())
    me = make_session("laptop", "blog")
    sent = send(conn, me, "desktop/api", "q", None, clock.now())
    got = inbox(conn, me, 0, clock.now(), replies_to=[sent.id])
    assert got.sent is not None
    assert got.sent[0]["wake"] is True and got.sent[0]["note"] == sent.note
    assert "reason" not in got.sent[0]
