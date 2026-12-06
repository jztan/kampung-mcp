import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from kampung_server.app import create_app
from kampung_server.deps import ServerDeps
from kampung_server.ratelimit import RateLimiter
from server_testlib import FakeClock
from test_hook_api import Machines, _register, bearer


@pytest.fixture
def client(db_path: Path, clock: FakeClock, machines: Machines) -> Iterator[TestClient]:
    deps = ServerDeps(db_path=db_path, clock=clock.now, limiter=RateLimiter())
    with TestClient(create_app(deps)) as c:
        yield c


def _row(conn: sqlite3.Connection, sid: str) -> tuple[Any, Any]:
    r = conn.execute(
        "SELECT waiting, waiting_since FROM sessions WHERE id = ?", (int(sid),)
    ).fetchone()
    return r[0], r[1]


def _post(client: TestClient, sid: str, key: str, **kw: Any) -> Any:
    return client.post(f"/v1/sessions/{sid}/waiting", headers=bearer(key), **kw)


def test_waiting_sets_and_echoes(
    client: TestClient, machines: Machines, conn: sqlite3.Connection
) -> None:
    key = machines["laptop"][1]
    sid = _register(client, key)
    r = _post(client, sid, key, json={"what": "Deploy staging"})
    assert r.status_code == 200 and r.json() == {"waiting": "Deploy staging"}
    waiting, since = _row(conn, sid)
    assert waiting == "Deploy staging" and since is not None


def test_waiting_null_or_missing_clears(
    client: TestClient, machines: Machines, conn: sqlite3.Connection
) -> None:
    key = machines["laptop"][1]
    sid = _register(client, key)
    for body in ({"what": None}, {}):
        _post(client, sid, key, json={"what": "x"})
        r = _post(client, sid, key, json=body)
        assert r.status_code == 200 and r.json() == {"waiting": None}
        assert _row(conn, sid) == (None, None)
    _post(client, sid, key, json={"what": "x"})
    assert _post(client, sid, key).json() == {"waiting": None}
    assert _row(conn, sid) == (None, None)


def test_waiting_bad_text_is_stored_as_a_tool_call(
    client: TestClient, machines: Machines, conn: sqlite3.Connection
) -> None:
    key = machines["laptop"][1]
    sid = _register(client, key)
    for bad in (7, ["a"], "", "x\x00y"):
        r = _post(client, sid, key, json={"what": bad})
        assert r.status_code == 200 and r.json() == {"waiting": "a tool call"}
        assert _row(conn, sid)[0] == "a tool call"


def test_waiting_refuses_another_machines_session(
    client: TestClient, machines: Machines
) -> None:
    sid = _register(client, machines["laptop"][1])
    desktop = machines["desktop"][1]
    r = _post(client, sid, desktop, json={"what": "x"})
    missing = _post(client, "9999", desktop, json={"what": "x"})
    assert r.status_code == missing.status_code == 404
    assert r.json() == missing.json()


def test_waiting_ended_session_409(client: TestClient, machines: Machines) -> None:
    key = machines["laptop"][1]
    sid = _register(client, key)
    client.post(f"/v1/sessions/{sid}/end", headers=bearer(key))
    r = _post(client, sid, key, json={"what": "x"})
    assert r.status_code == 409 and r.json()["error"] == "session_ended"


def test_waiting_has_its_own_limit(client: TestClient, machines: Machines) -> None:
    key = machines["laptop"][1]
    sid = _register(client, key)
    codes = [_post(client, sid, key, json={"what": "x"}).status_code for _ in range(60)]
    assert codes == [200] * 60
    assert _post(client, sid, key, json={"what": "x"}).status_code == 429
    # Approvals never spend a typed prompt's budget.
    turn = client.post(f"/v1/sessions/{sid}/human-turn", headers=bearer(key))
    assert turn.status_code == 200


def test_waiting_is_not_audited(
    client: TestClient, machines: Machines, conn: sqlite3.Connection
) -> None:
    key = machines["laptop"][1]
    sid = _register(client, key)
    _post(client, sid, key, json={"what": "x"})
    _post(client, sid, key, json={})
    n = conn.execute("SELECT count(*) FROM audit WHERE action LIKE '%waiting%'")
    assert n.fetchone()[0] == 0
