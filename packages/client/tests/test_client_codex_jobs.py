"""Codex threads that OpenAI's plugin for Claude Code starts are jobs, not
windows: Kampung must not register, refill, nudge or wake them."""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from client_testlib import LiveServer, db_query, git_repo, peer_send, run_hook
from kampung_client import hook

MISSING = object()


def transcript(tmp_path: Path, originator: str) -> str:
    path = tmp_path / f"rollout-{originator.replace(' ', '-')}.jsonl"
    meta = {"type": "session_meta", "payload": {"originator": originator}}
    path.write_text(json.dumps(meta) + "\n" + '{"type": "event_msg"}\n')
    return str(path)


def fire(
    home: Path, repo: Path, name: str, path: object, agent: str = "codex", **extra: str
) -> "subprocess.CompletedProcess[str]":
    event: dict[str, object] = {
        "hook_event_name": name,
        "session_id": "job-1",
        "cwd": str(repo),
        **extra,
    }
    if path is not MISSING:
        event["transcript_path"] = path
    return run_hook(home, event, "--agent", agent)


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
