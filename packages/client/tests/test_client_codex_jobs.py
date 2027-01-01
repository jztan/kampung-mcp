"""Codex threads that OpenAI's plugin for Claude Code starts are jobs, not
windows: Kampung must not register, refill, nudge or wake them."""

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from client_testlib import (
    LiveServer,
    RawMCP,
    db_query,
    git_repo,
    peer_send,
    run_hook,
    write_config,
)
from kampung_client import adapter, hook
from kampung_client.adapter import CodexWaker, SessionResolver
from test_client_codex_wake import call_inbox, calls, codex_start, fake_codex

MISSING = object()
BACKGROUND = "SELECT background FROM sessions WHERE agent_session_id = 'job-1'"


def transcript(tmp_path: Path, originator: str) -> str:
    path = tmp_path / f"rollout-{originator.replace(' ', '-')}.jsonl"
    meta = {"type": "session_meta", "payload": {"originator": originator}}
    path.write_text(json.dumps(meta) + "\n" + '{"type": "event_msg"}\n')
    return str(path)


def fire(
    home: Path,
    repo: Path,
    name: str,
    path: object,
    agent: str = "codex",
    companion: str = "claude-1",
    **extra: str,
) -> "subprocess.CompletedProcess[str]":
    event: dict[str, object] = {
        "hook_event_name": name,
        "session_id": "job-1",
        "cwd": str(repo),
        **extra,
    }
    if path is not MISSING:
        event["transcript_path"] = path
    env = {"CODEX_COMPANION_SESSION_ID": companion}
    return run_hook(home, event, "--agent", agent, env=env)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return git_repo(tmp_path, "api")


@pytest.mark.parametrize("kind", ["review", "task"])
def test_hooks_do_nothing_for_a_plugin_job(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path, kind: str
) -> None:
    # A window that has the mailbox, with mail waiting in it.
    run_hook(
        home,
        {"hook_event_name": "SessionStart", "session_id": "win", "cwd": str(repo)},
        "--agent",
        "codex",
    )
    peer_send(server, "laptop/api", "for the window")
    path = None if kind == "review" else transcript(tmp_path, "Claude Code")
    for name in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"):
        r = fire(home, repo, name, path, prompt="review this", tool_name="Bash")
        assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), name
    assert db_query(
        server,
        "SELECT agent_session_id FROM sessions WHERE machine_id = 1"
        " OR agent = 'codex'",
    ) == [("win",)]
    assert hook.read_session_file("job-1") is None
    assert not hook.turn_active("job-1")
    assert hook.codex_job("job-1") and not hook.codex_job("win")


def test_a_job_without_session_start_is_still_marked(
    home: Path, server: LiveServer, repo: Path
) -> None:
    # /codex:review fires UserPromptSubmit only.
    fire(home, repo, "UserPromptSubmit", None, prompt="review this")
    assert hook.codex_job("job-1")
    assert db_query(server, "SELECT id FROM sessions") == []


@pytest.mark.parametrize(
    "case", ["tui", "no key", "no file", "empty", "not json", "not utf-8", "odd shape"]
)
def test_when_unsure_the_thread_is_a_window(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path, case: str
) -> None:
    odd = tmp_path / "odd.jsonl"
    contents = {
        "empty": b"",
        "not json": b"{\n",
        "not utf-8": b"\xff\xfe\n",
        "odd shape": b'["Claude Code"]\n',
    }
    path: object = str(odd)
    if case in contents:
        odd.write_bytes(contents[case])
    elif case == "tui":
        path = transcript(tmp_path, "codex-tui")
    elif case == "no key":
        path = MISSING
    fire(home, repo, "SessionStart", path)
    assert db_query(server, "SELECT agent FROM sessions") == [("codex",)]
    assert not hook.codex_job("job-1")


def test_claude_code_is_never_a_codex_job(
    home: Path, server: LiveServer, repo: Path
) -> None:
    fire(home, repo, "SessionStart", None, agent="claude-code")
    assert db_query(server, "SELECT agent FROM sessions") == [("claude-code",)]
    assert not hook.codex_job("job-1")


def test_a_job_is_skipped_even_when_the_marker_cannot_be_written(
    home: Path, server: LiveServer, repo: Path
) -> None:
    hook.cache_dir().mkdir(parents=True, exist_ok=True)
    hook.codex_jobs_dir().write_text("in the way")
    r = fire(home, repo, "SessionStart", None)
    assert (r.returncode, r.stdout) == (0, "")
    assert db_query(server, "SELECT id FROM sessions") == []


def test_old_job_markers_are_swept(home: Path) -> None:
    hook.mark_codex_job("old")
    hook.mark_codex_job("new")
    then = time.time() - hook.SESSION_FILE_MAX_AGE - 60
    os.utime(hook.codex_jobs_dir() / "old", (then, then))
    hook.sweep_stale_files()
    assert hook.codex_job("new") and not hook.codex_job("old")


def test_a_job_thread_a_person_resumes_is_a_window_again(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    # `codex resume`, which the plugin suggests for a job or a transferred
    # conversation: the transcript still names the plugin, and a job's thread
    # keeps the plugin's approval setting.
    path = transcript(tmp_path, "Claude Code")
    fire(home, repo, "SessionStart", path)
    SessionResolver("codex", str(repo), wait=0).bind("job-1")
    assert db_query(server, BACKGROUND) == [(1,)]
    r = fire(home, repo, "SessionStart", path, companion="", source="resume")
    assert hook.CODEX_START_CONTEXT in r.stdout
    assert not hook.codex_job("job-1")
    assert db_query(server, BACKGROUND) == [(0,)]


def exec_events(
    home: Path, repo: Path, path: str, source: str
) -> list["subprocess.CompletedProcess[str]"]:
    first = fire(home, repo, "SessionStart", path, companion="", source=source)
    return [first] + [
        fire(home, repo, name, path, companion="", prompt="say hi", tool_name="Bash")
        for name in ("UserPromptSubmit", "PostToolUse", "Stop")
    ]


def test_hooks_do_nothing_for_codex_exec(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    codex_start(home, repo, "win")
    peer_send(server, "laptop/api", "for the window")
    path = transcript(tmp_path, "codex_exec")
    for r in exec_events(home, repo, path, "startup"):
        assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    assert hook.codex_job("job-1")
    assert db_query(server, BACKGROUND) == []


def test_an_exec_run_that_compacts_stays_a_job(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    # Codex fires SessionStart again after it shortens a long thread.
    path = transcript(tmp_path, "codex_exec")
    fire(home, repo, "SessionStart", path, companion="", source="startup")
    for r in exec_events(home, repo, path, "compact"):
        assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    assert hook.codex_job("job-1")
    assert db_query(server, BACKGROUND) == []


def test_a_resumed_exec_thread_that_compacts_stays_a_window(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    path = transcript(tmp_path, "codex_exec")
    fire(home, repo, "SessionStart", path, companion="", source="startup")
    fire(home, repo, "SessionStart", path, companion="", source="resume")
    exec_events(home, repo, path, "compact")
    assert not hook.codex_job("job-1")
    assert db_query(server, BACKGROUND) == [(0,)]


def test_an_exec_thread_a_person_resumes_is_a_window(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    path = transcript(tmp_path, "codex_exec")
    fire(home, repo, "SessionStart", path, companion="", source="startup")
    exec_events(home, repo, path, "resume")
    assert not hook.codex_job("job-1")
    typed = "SELECT background, typed_at IS NOT NULL FROM sessions"
    assert db_query(server, typed) == [(0, 1)]


def test_an_exec_thread_with_no_known_start_is_a_window(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    path = transcript(tmp_path, "codex_exec")
    fire(home, repo, "UserPromptSubmit", path, companion="", prompt="say hi")
    assert db_query(server, BACKGROUND) == [(0,)]


# A job that calls a Kampung tool by itself ------------------------------


def test_a_job_that_reads_its_inbox_leaves_the_windows_mail(
    home: Path, server: LiveServer, repo: Path
) -> None:
    codex_start(home, repo, "win")
    fire(home, repo, "SessionStart", None)
    peer_send(server, "laptop/api", "for the window")
    mcp = RawMCP(home, repo, agent="codex")
    try:
        mcp.initialize()
        assert "for the window" not in json.dumps(call_inbox(mcp, "job-1", "a"))
        assert db_query(server, BACKGROUND) == [(1,)]
        assert "for the window" in json.dumps(call_inbox(mcp, "win", "b"))
    finally:
        mcp.close()


def test_a_job_is_never_woken(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    codex, log = fake_codex(tmp_path)
    fire(home, repo, "SessionStart", None)
    mcp = RawMCP(home, repo, "--codex-bin", str(codex), agent="codex")
    try:
        mcp.initialize()
        call_inbox(mcp, "job-1")
        data = hook.read_session_file("job-1")
        assert data is not None
        peer_send(server, f"laptop/api#{data['suffix']}", "late mail")
        time.sleep(6)  # a window is woken within 2 s
        assert calls(log) == []
    finally:
        mcp.close()


def test_a_revived_job_stays_in_the_background(home: Path, server: LiveServer) -> None:
    hook.mark_codex_job("job-1")
    resolver = SessionResolver("codex", "/w/api", wait=0)
    resolver.bind("job-1")
    resolver.refresh()
    assert db_query(server, BACKGROUND) == [(1,)]


def test_an_unmarked_thread_is_a_foreground_session(
    home: Path, server: LiveServer
) -> None:
    SessionResolver("codex", "/w/api", wait=0).bind("job-1")
    assert db_query(server, BACKGROUND) == [(0,)]


def test_session_end_ends_a_jobs_session_and_its_marker(
    home: Path, server: LiveServer, repo: Path
) -> None:
    fire(home, repo, "SessionStart", None)
    SessionResolver("codex", str(repo), wait=0).bind("job-1")
    fire(home, repo, "SessionEnd", None)
    assert db_query(server, "SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]
    assert not hook.codex_job("job-1")


def test_session_end_of_an_unregistered_job_logs_no_error(
    home: Path, server: LiveServer, repo: Path
) -> None:
    fire(home, repo, "SessionStart", None)
    fire(home, repo, "SessionEnd", None)
    assert not hook.codex_job("job-1")
    assert not (hook.cache_dir() / "hooks.log").exists()


def test_a_window_marked_by_mistake_loses_the_marker(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    path = transcript(tmp_path, "codex-tui")
    fire(home, repo, "SessionStart", path)
    fire(home, repo, "UserPromptSubmit", None, prompt="odd")
    assert hook.codex_job("job-1")
    fire(home, repo, "UserPromptSubmit", path, prompt="typed")
    assert not hook.codex_job("job-1")


def test_a_window_that_becomes_a_job_moves_to_the_background(
    home: Path, server: LiveServer
) -> None:
    # The plugin continues (`--resume`) a thread a person had opened.
    resolver = SessionResolver("codex", "/w/api", wait=0)
    resolver.bind("job-1")
    assert db_query(server, BACKGROUND) == [(0,)]
    hook.mark_codex_job("job-1")
    resolver.bind("job-1")
    assert db_query(server, BACKGROUND) == [(1,)]


def test_the_marker_stays_when_the_end_call_fails(
    home: Path, server: LiveServer, repo: Path
) -> None:
    # The session is still live on the server, so it must not become wakeable.
    fire(home, repo, "SessionStart", None)
    SessionResolver("codex", str(repo), wait=0).bind("job-1")
    write_config(home, "http://127.0.0.1:9", "kmp_x")
    fire(home, repo, "SessionEnd", None)
    assert hook.codex_job("job-1")


def test_a_resumed_job_leaves_the_background_even_if_its_start_was_missed(
    home: Path, server: LiveServer
) -> None:
    # The hook drops the marker, then fails to register (server down): the
    # session file still says background.
    hook.mark_codex_job("job-1")
    resolver = SessionResolver("codex", "/w/api", wait=0)
    resolver.bind("job-1")
    assert db_query(server, BACKGROUND) == [(1,)]
    hook.unmark_codex_job({"session_id": "job-1"})
    resolver.bind("job-1")
    assert db_query(server, BACKGROUND) == [(0,)]


def test_a_thread_that_becomes_a_job_during_a_peek_is_not_woken(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver = SessionResolver("codex", "/w/api", wait=0)
    resolver.bound = "job-1"
    monkeypatch.setattr(resolver, "target", lambda: {"session": "1"})
    waker = CodexWaker(resolver, "/bin/false")
    peeks = 0

    async def get(session: object) -> tuple[dict[str, object], bool]:
        nonlocal peeks
        peeks += 1
        if peeks == 1:
            hook.mark_codex_job("job-1")  # the plugin takes the thread over
        return {"waiting": 1, "wakeable": 1, "newest": "msg_a"}, False

    queued: list[int] = []
    polls = 0

    async def fake_queue(thread: str, wakeable: int, address: str) -> None:
        queued.append(polls)

    async def fake_sleep(seconds: float) -> None:
        nonlocal polls
        polls += 1
        if polls == 2:
            hook.unmark_codex_job({"session_id": "job-1"})  # a window again
        if polls >= 4:
            raise asyncio.CancelledError

    fake_asyncio = SimpleNamespace(**vars(asyncio))
    fake_asyncio.sleep = fake_sleep
    monkeypatch.setattr(adapter, "asyncio", fake_asyncio)
    monkeypatch.setattr(waker.source, "get", get)
    monkeypatch.setattr(waker, "_queue", fake_queue)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(waker.poll())
    assert queued == [2]  # not while it was a job, once when it was a window


def test_a_marker_held_open_for_a_moment_is_still_removed(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows refuses to delete a file another program (a scanner) has open.
    hook.mark_codex_job("job-1")
    real = Path.unlink
    tries: list[Path] = []

    def busy(self: Path, missing_ok: bool = False) -> None:
        tries.append(self)
        if len(tries) < 3:
            raise PermissionError("in use")
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", busy)
    hook.unmark_codex_job({"session_id": "job-1"})
    assert not hook.codex_job("job-1")
