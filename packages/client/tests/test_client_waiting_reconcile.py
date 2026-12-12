"""The reconciler: a denied permission dialog leaves only the transcript."""

import asyncio
import json
import time
import types
from pathlib import Path
from typing import Any

import pytest

from kampung_client import adapter, hook
from kampung_client.adapter import SessionResolver

SID = "cc-1"
TOOL_INPUT = {"command": "mkdir ok1", "description": "Create directory ok1"}
OPENED = 1_000_000.0


def entry(content: object, kind: str = "user") -> str:
    return json.dumps({"type": kind, "message": {"content": content}})


def tool_use(tool_id: str = "toolu_X", tool_input: object = TOOL_INPUT) -> str:
    block = {"type": "tool_use", "id": tool_id, "name": "Bash", "input": tool_input}
    return entry([block], "assistant")


def result(text: str, tool_id: str = "toolu_X", error: bool = False) -> str:
    block = {
        "tool_use_id": tool_id,
        "type": "tool_result",
        "content": text,
        "is_error": error,
    }
    return entry([block])


def transcript(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch, home: Path) -> list[Any]:
    calls: list[Any] = []
    monkeypatch.setattr(hook, "api", lambda *a, **k: calls.append(a) or (200, {}))
    hook.write_session_file(SID, {"session": "2", "written_at": time.time()})
    return calls


def open_one(path: Path | str, opened_at: float = OPENED) -> str:
    hook.open_dialog(
        SID,
        {
            "tool_name": "Bash",
            "tool_input": TOOL_INPUT,
            "transcript_path": str(path),
        },
    )
    key = hook.dialog_key("Bash", TOOL_INPUT)
    file = hook.waiting_dir(SID) / f"{key}.json"
    data = json.loads(file.read_text())
    data["opened_at"] = opened_at
    file.write_text(json.dumps(data))
    return key


def test_reconcile_closes_an_approved_dialog(tmp_path: Path, posts: list[Any]) -> None:
    path = transcript(
        tmp_path, entry("hi"), tool_use(), result("(Bash completed with no output)")
    )
    open_one(path)
    assert hook.reconcile_waiting(SID, OPENED + 5) is True
    assert hook.open_dialogs(SID) == []
    assert posts and posts[-1][2] == {"what": None}


def test_reconcile_closes_a_rejected_dialog(tmp_path: Path, posts: list[Any]) -> None:
    path = transcript(
        tmp_path,
        tool_use(),
        result("The user doesn't want to proceed with this tool use.", error=True),
        entry([{"type": "text", "text": "[Request interrupted by user for tool use]"}]),
    )
    open_one(path)
    assert hook.reconcile_waiting(SID, OPENED + 5) is True
    assert hook.open_dialogs(SID) == []


def test_reconcile_keeps_an_open_dialog(tmp_path: Path, posts: list[Any]) -> None:
    path = transcript(tmp_path, entry("hi"), tool_use())
    open_one(path)
    hook.sync_waiting(SID, hook._Clock(5))
    posts.clear()
    assert hook.reconcile_waiting(SID, OPENED + 500) is False
    assert len(hook.open_dialogs(SID)) == 1
    assert posts == []  # .posted matches the open dialog


class Flaky:
    """api that fails while `fail` is set: raising (5xx, network) or 429."""

    def __init__(self, fail: str | None) -> None:
        self.fail = fail
        self.calls: list[Any] = []

    def __call__(self, *a: Any, **k: Any) -> tuple[int, dict[str, object]]:
        self.calls.append(a[2])
        if self.fail == "raise":
            raise hook.HttpStatusError("POST: HTTP 500", 500)
        if self.fail == "429":
            return 429, {"error": "rate_limited"}
        return 200, {}


def _posted() -> object:
    path = hook.waiting_dir(SID) / ".posted"
    return json.loads(path.read_text()) if path.exists() else None


@pytest.mark.parametrize("failure", ["raise", "429"])
def test_a_failed_clear_is_repaired_by_the_next_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, failure: str
) -> None:
    hook.write_session_file(SID, {"session": "2", "written_at": time.time()})
    api = Flaky(None)
    monkeypatch.setattr(hook, "api", api)
    path = transcript(tmp_path, tool_use())
    open_one(path)
    hook.sync_waiting(SID, hook._Clock(5))
    assert _posted() == {"what": "Create directory ok1"}
    path.write_text(path.read_text() + result("done") + "\n")
    api.fail = failure
    try:
        hook.reconcile_waiting(SID, OPENED + 5)
    except hook.HookError:
        pass
    assert hook.open_dialogs(SID) == []
    assert _posted() == {}  # unknown, so it is posted again
    api.fail, api.calls = None, []
    assert hook.reconcile_waiting(SID, OPENED + 15) is False
    assert api.calls == [{"what": None}]
    assert _posted() is None
    api.calls = []
    hook.reconcile_waiting(SID, OPENED + 25)
    assert api.calls == []


@pytest.mark.parametrize("failure", ["raise", "429"])
def test_a_failed_set_is_repaired_by_the_next_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, failure: str
) -> None:
    hook.write_session_file(SID, {"session": "2", "written_at": time.time()})
    api = Flaky(failure)
    monkeypatch.setattr(hook, "api", api)
    path = transcript(tmp_path, tool_use())
    open_one(path)
    try:
        hook.sync_waiting(SID, hook._Clock(5))
    except hook.HookError:
        pass
    assert _posted() == {}
    api.fail, api.calls = None, []
    assert hook.reconcile_waiting(SID, OPENED + 5) is False
    assert api.calls == [{"what": "Create directory ok1"}]
    assert _posted() == {"what": "Create directory ok1"}
    assert len(hook.open_dialogs(SID)) == 1  # .posted is not a dialog


def test_reconcile_ignores_a_result_for_another_call(
    tmp_path: Path, posts: list[Any]
) -> None:
    path = transcript(tmp_path, tool_use(), result("done", tool_id="toolu_other"))
    open_one(path)
    assert hook.reconcile_waiting(SID, OPENED + 5) is False


def test_reconcile_removes_after_two_minutes_when_not_found(
    tmp_path: Path, posts: list[Any]
) -> None:
    path = transcript(tmp_path, entry("hi"))
    open_one(path)
    assert hook.reconcile_waiting(SID, OPENED + 119) is False
    assert len(hook.open_dialogs(SID)) == 1
    assert hook.reconcile_waiting(SID, OPENED + 121) is True
    assert hook.open_dialogs(SID) == []


def test_reconcile_unreadable_transcript_counts_as_not_found(
    tmp_path: Path, posts: list[Any]
) -> None:
    open_one(tmp_path / "missing.jsonl")
    assert hook.reconcile_waiting(SID, OPENED + 119) is False
    assert hook.reconcile_waiting(SID, OPENED + 121) is True


def test_reconcile_empty_directory_does_nothing(
    monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    def boom(*a: object, **k: object) -> None:
        raise AssertionError("api called")

    monkeypatch.setattr(hook, "api", boom)
    assert hook.reconcile_waiting(SID, OPENED) is False


def test_dialog_closed_reads_the_newest_matching_call(tmp_path: Path) -> None:
    key = hook.dialog_key("Bash", TOOL_INPUT)
    path = transcript(
        tmp_path,
        tool_use("toolu_1"),
        result("ok", tool_id="toolu_1"),
        entry("a prompt as a plain string"),
        tool_use("toolu_2"),
    )
    assert hook.dialog_closed(path, "Bash", key) is False
    assert hook.dialog_closed(path, "Bash", "nomatch") is None


async def test_adapter_runs_reconcile_at_most_every_ten_seconds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, float]] = []
    clock = [100.0]
    monkeypatch.setattr(
        adapter,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time),
    )
    monkeypatch.setattr(adapter, "CHANNEL_POLL", 0.01)
    monkeypatch.setattr(
        hook, "reconcile_waiting", lambda sid, now: calls.append((sid, now)) or False
    )

    found = {"agent": "claude-code", "agent_session_id": SID, "session": "2"}
    resolver = SessionResolver("claude-code", str(tmp_path), wait=0)
    monkeypatch.setattr(resolver, "target", lambda: found)
    p = adapter._WakePoller(resolver, False)
    task = asyncio.get_running_loop().create_task(p._loop())
    try:
        await asyncio.sleep(0.2)
        assert [c[0] for c in calls] == [SID]
        clock[0] += 9
        await asyncio.sleep(0.1)
        assert len(calls) == 1
        clock[0] += 2
        await asyncio.sleep(0.1)
        assert len(calls) == 2
        found["agent"] = "codex"
        clock[0] += 60
        await asyncio.sleep(0.1)
        assert len(calls) == 2
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def _poller(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reconcile: Any
) -> tuple[adapter._WakePoller, list[int], list[float]]:
    monkeypatch.setattr(adapter, "CHANNEL_POLL", 0.01)
    monkeypatch.setattr(hook, "reconcile_waiting", reconcile)
    found = {"agent": "claude-code", "agent_session_id": SID, "session": "2"}
    resolver = SessionResolver("claude-code", str(tmp_path), wait=0)
    monkeypatch.setattr(resolver, "target", lambda: found)
    monkeypatch.setattr(hook, "idle_wake_on", lambda *a: True)
    p = adapter._WakePoller(resolver, False)
    gets: list[int] = []
    sleeps: list[float] = []

    async def get(_: object) -> tuple[dict[str, object], bool]:
        gets.append(1)
        return {"wakeable": 0}, False

    monkeypatch.setattr(p.source, "get", get)
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(delay)

    monkeypatch.setattr(adapter.asyncio, "sleep", sleep)
    return p, gets, sleeps


async def test_a_failing_reconcile_does_not_stop_the_wake_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home: Path
) -> None:
    def boom(sid: str, now: float) -> bool:
        raise OSError("disk")

    p, gets, sleeps = _poller(monkeypatch, tmp_path, boom)
    task = asyncio.get_running_loop().create_task(p._loop())
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(gets) >= 3
    assert set(sleeps) <= {0.01, 0.15}  # no backoff


async def test_a_blocked_reconcile_does_not_delay_wakes_or_repeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home: Path
) -> None:
    import threading

    release = threading.Event()
    started: list[int] = []

    def slow(sid: str, now: float) -> bool:
        started.append(1)
        release.wait(5)
        return False

    clock = [100.0]
    p, gets, _ = _poller(monkeypatch, tmp_path, slow)
    monkeypatch.setattr(
        adapter,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time),
    )
    task = asyncio.get_running_loop().create_task(p._loop())
    try:
        await asyncio.sleep(0.15)
        clock[0] += 50
        await asyncio.sleep(0.1)
        assert len(gets) >= 5
        assert started == [1]
    finally:
        release.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_dialog_closed_finds_a_call_larger_than_the_title_tail(tmp_path: Path) -> None:
    large = {"command": "write", "content": "x" * (100 * 1024)}
    path = transcript(tmp_path, entry("hi"), tool_use(tool_input=large))
    key = hook.dialog_key("Bash", large)
    assert hook.dialog_closed(path, "Bash", key) is False
