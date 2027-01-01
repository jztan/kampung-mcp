import io
import socket
import subprocess
import json
import sys
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from client_testlib import (
    LiveServer,
    db_query,
    git_repo,
    home_env,
    nearest_kept,
    peer_send,
    run_hook,
    scripted_server,
    write_config,
)
from kampung_client import hook, setup

REASON = "1 Kampung message(s) waiting. Call the kampung inbox tool to read them."
BLOCK_REASON = f"This is mail, not a failure. {REASON}"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return git_repo(tmp_path, "api")


def start(home: Path, repo: Path, sid: str = "cc-1", source: str = "startup") -> None:
    r = run_hook(
        home,
        {
            "hook_event_name": "SessionStart",
            "session_id": sid,
            "cwd": str(repo),
            "source": source,
        },
    )
    assert r.returncode == 0 and r.stdout == "", r.stderr


def event(name: str, sid: str = "cc-1", **kw: object) -> dict[str, object]:
    return {"hook_event_name": name, "session_id": sid, **kw}


def start_idle(
    home: Path, repo: Path, sid: str = "cc-1", source: str = "startup"
) -> dict[str, object]:
    r = run_hook(
        home,
        {
            "hook_event_name": "SessionStart",
            "session_id": sid,
            "cwd": str(repo),
            "source": source,
        },
        "--idle-wake",
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)  # type: ignore[no-any-return]


def test_session_start_registers_and_writes_file(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    f = hook.read_session_file("cc-1")
    assert f is not None and f["mailbox"] == "laptop/api" and f["hooks"] is True
    first = f["ancestors"][0][0]  # type: ignore[index]
    assert first == nearest_kept(os.getpid())


def test_session_start_in_a_background_session_says_so(
    home: Path,
    server: LiveServer,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    start(home, repo)
    assert db_query(server, "SELECT background FROM sessions") == [(0,)]
    monkeypatch.setattr(
        "client_testlib.home_env",
        lambda h, _real=home_env: {**_real(h), "CLAUDE_JOB_DIR": str(tmp_path)},
    )
    start(home, repo, sid="cc-2", source="fork")
    rows = db_query(server, "SELECT agent_session_id, background FROM sessions")
    assert sorted(rows) == [("cc-1", 0), ("cc-2", 1)]
    f = hook.read_session_file("cc-2")
    assert f is not None and f["background"] is True


def test_a_codex_session_never_inherits_background(
    home: Path,
    server: LiveServer,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A codex started from a background Claude Code session's shell inherits
    # CLAUDE_JOB_DIR; only Claude Code sets it for itself.
    monkeypatch.setattr(
        "client_testlib.home_env",
        lambda h, _real=home_env: {**_real(h), "CLAUDE_JOB_DIR": str(tmp_path)},
    )
    r = run_hook(
        home,
        {
            "hook_event_name": "SessionStart",
            "session_id": "cx-1",
            "cwd": str(repo),
            "source": "startup",
        },
        "--agent",
        "codex",
    )
    assert r.returncode == 0, r.stderr
    assert db_query(server, "SELECT agent, background FROM sessions") == [("codex", 0)]


def test_stop_blocks_when_wakeable(home: Path, server: LiveServer, repo: Path) -> None:
    start(home, repo)
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, event("Stop", stop_hook_active=False))
    assert r.returncode == 0
    assert json.loads(r.stdout) == {"decision": "block", "reason": BLOCK_REASON}


def test_stop_never_blocks_twice(home: Path, server: LiveServer, repo: Path) -> None:
    start(home, repo)
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, event("Stop", stop_hook_active=True))
    assert r.returncode == 0 and r.stdout == ""


def test_stop_ignores_no_wake_mail(home: Path, server: LiveServer, repo: Path) -> None:
    start(home, repo)
    peer_send(server, "laptop/api", "held", held=True)
    assert run_hook(home, event("Stop")).stdout == ""


def test_stop_quiet_without_mail(home: Path, server: LiveServer, repo: Path) -> None:
    start(home, repo)
    assert run_hook(home, event("Stop")).stdout == ""


def _used(server: LiveServer, sid: int) -> int:
    rows = db_query(
        server,
        "SELECT mb.wakes_since_refill FROM sessions s "
        "JOIN mailboxes mb ON mb.id = s.mailbox_id WHERE s.id = ?",
        sid,
    )
    return int(str(rows[0][0]))


def _use(server: LiveServer, sid: int) -> None:
    db_query(
        server,
        "UPDATE mailboxes SET wakes_since_refill = 30 "
        "WHERE id = (SELECT mailbox_id FROM sessions WHERE id = ?)",
        sid,
    )


def test_user_prompt_refills(home: Path, server: LiveServer, repo: Path) -> None:
    start(home, repo)
    sid = int(str(hook.read_session_file("cc-1")["session"]))  # type: ignore[index]
    _use(server, sid)
    r = run_hook(home, event("UserPromptSubmit", prompt="hi"))
    assert r.returncode == 0, r.stderr
    assert _used(server, sid) == 0


def test_user_prompt_registers_when_file_missing(
    home: Path, server: LiveServer, repo: Path
) -> None:
    r = run_hook(home, event("UserPromptSubmit", cwd=str(repo), prompt="hi"))
    assert r.returncode == 0, r.stderr
    assert hook.read_session_file("cc-1") is not None


def test_session_ended_is_revived_by_hook(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    sid = int(str(hook.read_session_file("cc-1")["session"]))  # type: ignore[index]
    server.admin.end_session(sid, "admin:cli")
    run_hook(home, event("UserPromptSubmit", cwd=str(repo), prompt="hi"))
    assert db_query(server, "SELECT ended_at FROM sessions WHERE id = ?", sid) == [
        (None,)
    ]
    assert hook.read_session_file("cc-1")["session"] == str(sid)  # type: ignore[index]


def test_deleted_session_is_registered_again_by_hook(
    home: Path, server: LiveServer, repo: Path
) -> None:
    # The server's cleanup deletes sessions long after they end; the next
    # hook call gets 404 and must register a fresh session, not give up.
    start(home, repo)
    sid = int(str(hook.read_session_file("cc-1")["session"]))  # type: ignore[index]
    db_query(server, "DELETE FROM sessions WHERE id = ?", sid)
    run_hook(home, event("UserPromptSubmit", cwd=str(repo), prompt="hi"))
    assert hook.read_session_file("cc-1") is not None
    live = db_query(
        server,
        "SELECT count(*) FROM sessions WHERE agent_session_id = 'cc-1' "
        "AND ended_at IS NULL",
    )
    assert live == [(1,)]


def test_session_end_ends_and_deletes_file(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    sid = int(str(hook.read_session_file("cc-1")["session"]))  # type: ignore[index]
    assert run_hook(home, event("SessionEnd", reason="exit")).stdout == ""
    assert hook.read_session_file("cc-1") is None
    ended = db_query(server, "SELECT ended_at FROM sessions WHERE id = ?", sid)
    assert ended[0][0] is not None


def test_clear_sequence(home: Path, server: LiveServer, repo: Path) -> None:
    start(home, repo, "cc-1")
    first = hook.read_session_file("cc-1")
    run_hook(home, event("SessionEnd", "cc-1", reason="clear"))
    start(home, repo, "cc-2", source="clear")
    second = hook.read_session_file("cc-2")
    assert hook.read_session_file("cc-1") is None and second is not None
    assert first is not None and first["session"] != second["session"]


def test_server_down_fails_open_fast(home: Path, repo: Path) -> None:
    write_config(home, "http://10.255.255.1:9", "kmp_x")
    hook.write_session_file("cc-1", {"session": "1", "ancestors": []})
    t = time.monotonic()
    r = run_hook(home, event("Stop"))
    assert r.returncode == 0 and r.stdout == ""
    assert time.monotonic() - t < 4
    assert "Stop" in (home / ".cache" / "kampung" / "hooks.log").read_text()


class _Slow(BaseHTTPRequestHandler):
    def _reply(self, status: int, body: dict[str, object]) -> None:
        time.sleep(1.9)
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.endswith("/human-turn"):
            self._reply(409, {"error": "session_ended", "hint": ""})
        else:
            self._reply(200, {"session": "1", "suffix": "ab", "mailbox": "laptop/api"})

    def log_message(self, *args: object) -> None:
        pass


def test_slow_server_respects_overall_deadline(home: Path, repo: Path) -> None:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Slow)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    write_config(home, f"http://127.0.0.1:{httpd.server_address[1]}", "kmp_x")
    hook.write_session_file("cc-1", {"session": "1", "ancestors": []})
    t = time.monotonic()
    r = run_hook(
        home, event("UserPromptSubmit", cwd=str(repo), prompt="hi"), patient=False
    )
    elapsed = time.monotonic() - t
    httpd.shutdown()
    assert r.returncode == 0 and r.stdout == ""
    assert elapsed < 5.0, elapsed


def test_stop_re_registers_only_once_for_a_session_that_stays_ended(
    home: Path, repo: Path
) -> None:
    httpd, hits = scripted_server(409)
    write_config(home, f"http://127.0.0.1:{httpd.server_address[1]}", "kmp_x")
    hook.write_session_file("cc-1", {"session": "1", "ancestors": []})
    r = run_hook(home, event("Stop", cwd=str(repo)))
    httpd.shutdown()
    assert r.returncode == 0 and r.stdout == ""
    # A session file without branch_sent (as a 0.5 client wrote) sends the
    # branch once, on the peek and on its retry.
    assert [h.split("?")[0] for h in hits] == [
        "GET /v1/sessions/1/peek",
        "POST /v1/sessions",
        "GET /v1/sessions/2/peek",
    ]
    assert "HTTP 409" in (home / ".cache" / "kampung" / "hooks.log").read_text()


def test_stop_with_a_revoked_key_fails_open_without_registering(
    home: Path, repo: Path
) -> None:
    httpd, hits = scripted_server(401)
    write_config(home, f"http://127.0.0.1:{httpd.server_address[1]}", "kmp_x")
    hook.write_session_file("cc-1", {"session": "1", "ancestors": []})
    r = run_hook(home, event("Stop", cwd=str(repo)))
    httpd.shutdown()
    assert r.returncode == 0 and r.stdout == ""
    assert [h.split("?")[0] for h in hits] == ["GET /v1/sessions/1/peek"]
    assert "HTTP 401" in (home / ".cache" / "kampung" / "hooks.log").read_text()


def test_missing_config_fails_open(home: Path) -> None:
    r = run_hook(home, event("Stop"))
    assert r.returncode == 0 and r.stdout == ""
    assert "config.json" in (home / ".cache" / "kampung" / "hooks.log").read_text()


def test_garbage_stdin_fails_open(home: Path) -> None:
    assert hook.main([], io.StringIO("not json")) == 0
    assert (home / ".cache" / "kampung" / "hooks.log").exists()


def test_unknown_event_is_ignored(home: Path) -> None:
    assert hook.main([], io.StringIO(json.dumps(event("PreToolUse")))) == 0


def test_stuck_handler_is_cut_off_at_the_deadline(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # DNS, ps and git calls are not bounded by HTTP timeouts; the whole run is.
    write_config(home, "http://127.0.0.1:9", "kmp_x")
    monkeypatch.setattr(hook, "HOOK_DEADLINE", 0.5)
    monkeypatch.setitem(hook.HANDLERS, "Stop", lambda event, clock: time.sleep(30))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    t = time.monotonic()
    assert hook.main([], io.StringIO(json.dumps(event("Stop")))) == 0
    assert time.monotonic() - t < 2
    assert out.getvalue() == ""
    assert "deadline" in (home / ".cache" / "kampung" / "hooks.log").read_text()


CHANNEL_PROMPT = '<channel source="kampung">\n1 Kampung message(s) waiting.\n</channel>'


def test_channel_prompt_does_not_refill(
    home: Path, server: LiveServer, repo: Path
) -> None:
    # A turn started by a Channels push is not the user typing.
    start(home, repo)
    sid = int(str(hook.read_session_file("cc-1")["session"]))  # type: ignore[index]
    _use(server, sid)
    r = run_hook(home, event("UserPromptSubmit", prompt=CHANNEL_PROMPT))
    assert r.returncode == 0 and r.stdout == ""
    assert _used(server, sid) == 30


NUDGE = {
    "hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": REASON,
    }
}


def tool_used(name: str = "Bash") -> dict[str, object]:
    return event("PostToolUse", tool_name=name, tool_input={})


def test_post_tool_use_nudges_once_per_new_mail(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    peer_send(server, "laptop/api", "while you work")
    first = run_hook(home, tool_used())
    assert json.loads(first.stdout) == NUDGE
    # Same mail, later tool call past the throttle window: no repeat.
    state = hook.cache_dir() / "nudge" / "cc-1.json"
    expire_throttle(state)
    assert run_hook(home, tool_used()).stdout == ""


def expire_throttle(state: Path) -> None:
    """Move the last check out of the throttle window, keeping what was seen."""
    data = json.loads(state.read_text())
    state.write_text(json.dumps({**data, "checked": 0}))


def test_post_tool_use_nudges_when_one_message_replaces_another(
    home: Path, server: LiveServer, repo: Path
) -> None:
    # The count stays at 1, so only the newest id shows the mail is new.
    start(home, repo)
    peer_send(server, "laptop/api", "first")
    assert json.loads(run_hook(home, tool_used()).stdout) == NUDGE
    db_query(server, "UPDATE messages SET delivered_at = sent_at")  # read elsewhere
    peer_send(server, "laptop/api", "second")
    expire_throttle(hook.cache_dir() / "nudge" / "cc-1.json")
    assert json.loads(run_hook(home, tool_used()).stdout) == NUDGE


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_nudge_state_treats_non_finite_checked_as_zero(
    tmp_path: Path, bad: str
) -> None:
    state = tmp_path / "cc-1.json"
    state.write_text(f'{{"checked": {bad}, "notified": "m7"}}')
    assert hook._nudge_state(state) == {"checked": 0.0, "notified": "m7"}


def test_post_tool_use_is_throttled(home: Path, server: LiveServer, repo: Path) -> None:
    start(home, repo)
    assert run_hook(home, tool_used()).stdout == ""  # checked now, nothing waiting
    peer_send(server, "laptop/api", "arrives inside the window")
    assert run_hook(home, tool_used()).stdout == ""  # within 30 s: no HTTP, no nudge


def test_post_tool_use_skips_kampung_tools(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    peer_send(server, "laptop/api", "hello")
    assert run_hook(home, tool_used("mcp__kampung__inbox")).stdout == ""
    assert (
        not (hook.cache_dir() / "nudge" / "cc-1.json").exists()
        or json.loads((hook.cache_dir() / "nudge" / "cc-1.json").read_text())[
            "notified"
        ]
        is None
    )


def test_post_tool_use_fails_open(home: Path, repo: Path) -> None:
    write_config(home, "http://10.255.255.1:9", "kmp_x")
    hook.write_session_file("cc-1", {"session": "1", "ancestors": []})
    r = run_hook(home, tool_used())
    assert r.returncode == 0 and r.stdout == ""


def test_session_end_removes_nudge_state(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    run_hook(home, tool_used())
    assert (hook.cache_dir() / "nudge" / "cc-1.json").exists()
    run_hook(home, event("SessionEnd", reason="exit"))
    assert not (hook.cache_dir() / "nudge" / "cc-1.json").exists()


def test_post_tool_use_throttles_even_when_server_is_down(home: Path) -> None:
    # Review fix: an unreachable server must not cost every tool call 2 s.
    write_config(home, "http://10.255.255.1:9", "kmp_x")
    hook.write_session_file("cc-1", {"session": "1", "ancestors": []})
    run_hook(home, tool_used())  # one slow attempt is allowed
    t = time.monotonic()
    r = run_hook(home, tool_used())
    assert r.returncode == 0 and r.stdout == ""
    assert time.monotonic() - t < 1.0


# Codex ------------------------------------------------------------------


def codex_start(
    home: Path, repo: Path, sid: str = "cx-1", *extra: str
) -> "subprocess.CompletedProcess[str]":
    return run_hook(
        home,
        {
            "hook_event_name": "SessionStart",
            "session_id": sid,
            "cwd": str(repo),
            "source": "startup",
        },
        "--agent",
        "codex",
        *extra,
    )


def codex(home: Path, ev: dict[str, object]) -> "subprocess.CompletedProcess[str]":
    return run_hook(home, ev, "--agent", "codex")


def test_codex_session_start_registers_codex_without_ancestry(
    home: Path, server: LiveServer, repo: Path
) -> None:
    r = codex_start(home, repo)
    assert r.returncode == 0
    f = hook.read_session_file("cx-1")
    assert f is not None
    assert f["agent"] == "codex" and f["hooks"] is True and f["ancestors"] == []
    assert db_query(server, "SELECT agent, hooks FROM sessions") == [("codex", 1)]
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart"
    assert out["additionalContext"] == hook.CODEX_START_CONTEXT


def test_stray_shell_args_are_ignored(
    home: Path, server: LiveServer, repo: Path
) -> None:
    r = codex_start(home, repo, "cx-1", "||", "true")
    assert r.returncode == 0
    f = hook.read_session_file("cx-1")
    assert f is not None and f["agent"] == "codex"


def test_wake_prompt_does_not_refill(
    home: Path, server: LiveServer, repo: Path
) -> None:
    # A turn started by `codex queue` is not the user typing.
    codex_start(home, repo)
    sid = int(str(hook.read_session_file("cx-1")["session"]))  # type: ignore[index]
    _use(server, sid)
    prompt = f"{hook.WAKE_PREFIX} laptop/api#3f: {REASON}"
    r = codex(home, event("UserPromptSubmit", "cx-1", prompt=prompt))
    assert r.returncode == 0 and r.stdout == ""
    assert _used(server, sid) == 30
    codex(home, event("UserPromptSubmit", "cx-1", prompt="typed"))
    assert _used(server, sid) == 0


def test_codex_stop_blocks_once(home: Path, server: LiveServer, repo: Path) -> None:
    codex_start(home, repo)
    peer_send(server, "laptop/api", "hello")
    r = codex(home, event("Stop", "cx-1", stop_hook_active=False))
    assert json.loads(r.stdout) == {"decision": "block", "reason": BLOCK_REASON}
    again = codex(home, event("Stop", "cx-1", stop_hook_active=True))
    assert again.returncode == 0 and again.stdout == ""


def test_codex_post_tool_use_nudges_and_skips_kampung_tools(
    home: Path, server: LiveServer, repo: Path
) -> None:
    codex_start(home, repo)
    peer_send(server, "laptop/api", "while you work")
    used = event("PostToolUse", "cx-1", tool_name="mcp__kampung__inbox")
    assert codex(home, used).stdout == ""
    state = hook.cache_dir() / "nudge" / "cx-1.json"
    state.write_text(json.dumps({"checked": 0, "notified": 0}))
    bash = event("PostToolUse", "cx-1", tool_name="Bash", tool_input={})
    assert json.loads(codex(home, bash).stdout) == NUDGE


def test_codex_session_end_is_cut_off_before_codex_cancels_it(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Codex cancels SessionEnd hooks at 3 s; anything unbounded (DNS, ps) must
    # still finish first, and the session file must still go.
    write_config(home, "http://127.0.0.1:9", "kmp_x")
    hook.write_session_file("cx-1", {"session": "1", "ancestors": []})
    monkeypatch.setattr(hook, "api", lambda *a, **k: time.sleep(30))
    t = time.monotonic()
    ev = json.dumps(event("SessionEnd", "cx-1", reason="other"))
    assert hook.main(["--agent", "codex"], io.StringIO(ev)) == 0
    assert time.monotonic() - t < 2.9
    assert hook.read_session_file("cx-1") is None


def test_codex_turn_is_busy_from_prompt_to_stop(
    home: Path, server: LiveServer, repo: Path
) -> None:
    # The waker must not queue a wake into a running turn: Codex would run it
    # after the turn, when the mail has already been read.
    codex_start(home, repo)
    assert not hook.turn_active("cx-1")
    codex(home, event("UserPromptSubmit", "cx-1", prompt="typed"))
    assert hook.turn_active("cx-1")
    codex(home, event("Stop", "cx-1", stop_hook_active=False))
    assert not hook.turn_active("cx-1")


def test_codex_turn_stays_busy_while_stop_blocks(
    home: Path, server: LiveServer, repo: Path
) -> None:
    codex_start(home, repo)
    codex(home, event("UserPromptSubmit", "cx-1", prompt=f"{hook.WAKE_PREFIX} x"))
    assert hook.turn_active("cx-1")  # a wake turn is a turn too
    peer_send(server, "laptop/api", "hello")
    codex(home, event("Stop", "cx-1", stop_hook_active=False))
    assert hook.turn_active("cx-1")  # blocked: the turn goes on
    codex(home, event("Stop", "cx-1", stop_hook_active=True))
    assert not hook.turn_active("cx-1")


def test_claude_code_turns_are_not_marked(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    run_hook(home, event("UserPromptSubmit", "cc-1", prompt="typed"))
    assert not hook.turn_active("cc-1")


def test_codex_stop_cut_off_at_the_deadline_ends_the_turn(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Stop that times out prints no block, so the turn is over; a mark left
    # behind would hold back idle wakes until it goes stale.
    write_config(home, "http://127.0.0.1:9", "kmp_x")
    hook.write_session_file("cx-1", {"session": "1", "ancestors": []})
    hook.mark_turn("cx-1")
    monkeypatch.setattr(hook, "api", lambda *a, **k: time.sleep(30))
    monkeypatch.setattr(hook, "HOOK_DEADLINE", 0.5)
    ev = json.dumps(event("Stop", "cx-1", stop_hook_active=False))
    assert hook.main(["--agent", "codex"], io.StringIO(ev)) == 0
    assert not hook.turn_active("cx-1")


# Idle wake: the wake file and the watch ---------------------------------


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork"])
def test_session_start_with_idle_wake_returns_the_watch(
    home: Path, server: LiveServer, repo: Path, source: str
) -> None:
    out = start_idle(home, repo, source=source)
    wake = hook.wake_path("cc-1")
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "watchPaths": [str(wake)],
        }
    }
    assert wake.read_text() == ""
    if os.name != "nt":
        assert wake.parent.stat().st_mode & 0o777 == 0o700
    assert db_query(server, "SELECT idle_wake FROM sessions") == [(1,)]


def test_session_start_without_the_flag_is_unchanged(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)  # asserts stdout == ""
    assert not hook.wake_dir().exists()
    assert db_query(server, "SELECT idle_wake FROM sessions") == [(0,)]


def test_codex_ignores_idle_wake(home: Path, server: LiveServer, repo: Path) -> None:
    ev = {"hook_event_name": "SessionStart", "session_id": "cx-1", "cwd": str(repo)}
    plain = run_hook(home, ev, "--agent", "codex")
    flagged = run_hook(home, ev, "--agent", "codex", "--idle-wake")
    assert flagged.stdout == plain.stdout and "watchPaths" not in flagged.stdout
    assert not hook.wake_dir().exists()
    assert db_query(server, "SELECT idle_wake FROM sessions") == [(0,)]


def test_the_watch_is_returned_when_the_server_is_down(home: Path, repo: Path) -> None:
    write_config(home, "http://127.0.0.1:9", "kmp_x")  # nothing listens there
    out = start_idle(home, repo)
    watch = out["hookSpecificOutput"]["watchPaths"]  # type: ignore[index]
    assert watch == [str(hook.wake_path("cc-1"))]


def test_the_watch_is_returned_when_register_outlives_the_deadline(
    home: Path,
    server: LiveServer,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    release = threading.Event()

    def stuck(*args: object, **kwargs: object) -> dict[str, object]:
        # The cut-off handler thread lives on after `main` returns. It must
        # end with this test and save nothing: a session file written late
        # would land in whichever test runs then.
        release.wait(30)
        raise hook.HookError("released")

    monkeypatch.setattr(hook, "HOOK_DEADLINE", 0.3)
    monkeypatch.setattr(hook, "register", stuck)
    ev = {
        "hook_event_name": "SessionStart",
        "session_id": "cc-1",
        "cwd": str(repo),
        "source": "startup",
    }
    try:
        assert hook.main(["--idle-wake"], io.StringIO(json.dumps(ev))) == 0
        out = json.loads(capsys.readouterr().out)
        watch = out["hookSpecificOutput"]["watchPaths"]
        assert watch == [str(hook.wake_path("cc-1"))]
    finally:
        release.set()


def test_a_later_register_reports_idle_wake_only_with_a_wake_file(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)  # no flag, no wake file
    run_hook(home, event("UserPromptSubmit", prompt="hi", cwd=str(repo)))
    assert db_query(server, "SELECT idle_wake FROM sessions") == [(0,)]
    hook.ensure_wake_file("cc-1")
    hook.delete_session_file("cc-1")  # forces a re-register
    run_hook(home, event("UserPromptSubmit", prompt="hi", cwd=str(repo)))
    assert db_query(server, "SELECT idle_wake FROM sessions") == [(1,)]


def test_a_task_notification_prompt_is_not_typing(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    prompt = "<task-notification>\n<summary>Stop hook feedback</summary>"
    run_hook(home, event("UserPromptSubmit", prompt=prompt, cwd=str(repo)))
    assert db_query(server, "SELECT typed_at FROM sessions") == [(None,)]


def test_session_end_deletes_the_wake_and_ack_files(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    hook.ack_path("cc-1").write_text("t")
    run_hook(home, event("SessionEnd", reason="clear"))
    assert not hook.wake_path("cc-1").exists() and not hook.ack_path("cc-1").exists()


def test_session_end_deletes_the_wake_file_without_a_session_file(
    home: Path, server: LiveServer, repo: Path
) -> None:
    hook.ensure_wake_file("cc-1")
    run_hook(home, event("SessionEnd", reason="clear"))
    assert not hook.wake_path("cc-1").exists()


# Idle wake: the FileChanged wake hook and the hooks that keep the watch ----


def changed(sid: str = "cc-1", path: Path | None = None) -> dict[str, object]:
    return event(
        "FileChanged",
        sid,
        event="change",
        file_path=str(path or hook.wake_path(sid)),
    )


def test_wake_hook_exits_2_with_the_reason_when_mail_waits(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    token = hook.write_wake_token("cc-1")
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, changed(), "--wake")
    assert r.returncode == 2 and r.stdout == ""
    assert r.stderr.strip() == BLOCK_REASON
    assert hook.read_token(hook.ack_path("cc-1")) == token
    log = home / ".cache" / "kampung" / "hooks.log"
    assert not log.exists() or "Wake" not in log.read_text()


def test_wake_hook_acks_and_exits_0_without_mail(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    token = hook.write_wake_token("cc-1")
    peer_send(server, "laptop/api", "held", held=True)
    r = run_hook(home, changed(), "--wake")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    assert hook.read_token(hook.ack_path("cc-1")) == token


def test_wake_hook_acks_each_new_token(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")
    run_hook(home, changed(), "--wake")
    second = hook.write_wake_token("cc-1")
    run_hook(home, changed(), "--wake")
    assert hook.read_token(hook.ack_path("cc-1")) == second
    names = sorted(p.name for p in hook.wake_dir().iterdir())
    assert names == ["cc-1", "cc-1.ack"]  # no temp file left


def test_wake_hook_ignores_another_file(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, changed(path=tmp_path / "other-tool.env"), "--wake")
    assert r.returncode == 0 and not hook.ack_path("cc-1").exists()


def test_wake_hook_ignores_another_sessions_wake_file(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    hook.ensure_wake_file("cc-2")
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, changed(path=hook.wake_path("cc-2")), "--wake")
    assert r.returncode == 0 and not hook.ack_path("cc-1").exists()
    assert not hook.ack_path("cc-2").exists()


def test_wake_hook_without_a_file_path_exits_0(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, event("FileChanged"), "--wake")
    assert (r.returncode, r.stdout) == (0, "")
    assert not hook.ack_path("cc-1").exists()


def test_wake_hook_matches_its_file_under_another_spelling(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")
    peer_send(server, "laptop/api", "hello")
    wake = hook.wake_path("cc-1")
    other = wake.parent / ".." / "wake" / wake.name
    assert run_hook(home, changed(path=other), "--wake").returncode == 2


@pytest.mark.parametrize("status", [404, 409])
def test_wake_hook_never_registers_or_revives(
    home: Path, repo: Path, status: int
) -> None:
    httpd, hits = scripted_server(status)
    try:
        write_config(home, f"http://127.0.0.1:{httpd.server_port}", "kmp_x")
        hook.write_session_file("cc-1", {"session": "2", "agent": "claude-code"})
        hook.ensure_wake_file("cc-1")
        token = hook.write_wake_token("cc-1")
        r = run_hook(home, changed(), "--wake")
    finally:
        httpd.shutdown()
    assert r.returncode == 0 and hits == ["GET /v1/sessions/2/peek"]
    assert hook.read_token(hook.ack_path("cc-1")) == token


def _wake_run(
    home: Path, httpd: ThreadingHTTPServer, *args: str
) -> "subprocess.CompletedProcess[str]":
    write_config(home, f"http://127.0.0.1:{httpd.server_port}", "kmp_x")
    hook.write_session_file("cc-1", {"session": "2", "agent": "claude-code"})
    hook.ensure_wake_file("cc-1")
    hook.write_wake_token("cc-1")
    try:
        return run_hook(home, changed(), "--wake", *args)
    finally:
        httpd.shutdown()


def test_wake_hook_retries_a_failed_peek(home: Path, repo: Path) -> None:
    httpd, hits = scripted_server(200, fail_first=1, then={"wakeable": 1})
    r = _wake_run(home, httpd)
    assert r.returncode == 2 and r.stderr.strip() == BLOCK_REASON
    assert hits == ["GET /v1/sessions/2/peek"] * 2


def test_wake_hook_retry_without_mail_exits_0(home: Path, repo: Path) -> None:
    httpd, hits = scripted_server(200, fail_first=1, then={"wakeable": 0})
    r = _wake_run(home, httpd)
    assert (r.returncode, r.stderr) == (0, "")
    assert hits == ["GET /v1/sessions/2/peek"] * 2


def test_wake_hook_wakes_anyway_when_the_server_keeps_failing(
    home: Path, repo: Path
) -> None:
    httpd, hits = scripted_server(200, fail_first=2)
    r = _wake_run(home, httpd)
    assert r.returncode == 2 and r.stderr.strip() == hook.WAKE_BLIND_REASON
    assert hits == ["GET /v1/sessions/2/peek"] * 2
    assert hook.read_token(hook.ack_path("cc-1")) is not None


def test_wake_hook_wakes_anyway_when_the_server_is_down(home: Path, repo: Path) -> None:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()  # nothing listens there now
    write_config(home, f"http://127.0.0.1:{port}", "kmp_x")
    hook.write_session_file("cc-1", {"session": "2", "agent": "claude-code"})
    hook.ensure_wake_file("cc-1")
    hook.write_wake_token("cc-1")
    r = run_hook(home, changed(), "--wake")
    assert r.returncode == 2 and r.stderr.strip() == hook.WAKE_BLIND_REASON


def test_wake_hook_does_not_wake_for_an_ended_session(home: Path, repo: Path) -> None:
    write_config(home, "http://127.0.0.1:9", "kmp_x")  # unreachable, never asked
    hook.ensure_wake_file("cc-1")  # no session file: the session ended
    hook.write_wake_token("cc-1")
    r = run_hook(home, changed(), "--wake")
    assert (r.returncode, r.stderr) == (0, "")


@pytest.mark.parametrize(
    "answer",
    [
        b"Content-Length: 100\r\n\r\n{",  # the body ends 99 bytes early
        b"Content-Length: 0\r\n\r\n",
        b"Content-Length: 15\r\n\r\n<html>login</ht",  # a proxy's own page
    ],
    ids=["cut short", "empty", "not ours"],
)
def test_wake_hook_wakes_anyway_on_a_garbled_reply(
    home: Path, repo: Path, answer: bytes
) -> None:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\n" + answer)
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    write_config(home, f"http://127.0.0.1:{srv.getsockname()[1]}", "kmp_x")
    hook.write_session_file("cc-1", {"session": "2", "agent": "claude-code"})
    hook.ensure_wake_file("cc-1")
    hook.write_wake_token("cc-1")
    try:
        r = run_hook(home, changed(), "--wake")
    finally:
        srv.close()
    assert r.returncode == 2 and r.stderr.strip() == hook.WAKE_BLIND_REASON


def test_wake_deadline_leaves_room_under_the_hook_timeout() -> None:
    assert hook.WAKE_DEADLINE + 0.5 <= setup.HOOK_TIMEOUT
    assert hook.HOOK_DEADLINE == 4.0


def test_wake_hook_exits_0_on_a_broken_config(home: Path, repo: Path) -> None:
    (home / ".config" / "kampung").mkdir(parents=True)
    (home / ".config" / "kampung" / "config.json").write_text("{not json")
    hook.ensure_wake_file("cc-1")
    assert run_hook(home, changed(), "--wake").returncode == 0


def test_wake_hook_exits_0_without_a_session_file(
    home: Path, server: LiveServer
) -> None:
    hook.ensure_wake_file("cc-1")
    token = hook.write_wake_token("cc-1")
    assert run_hook(home, changed(), "--wake").returncode == 0
    assert hook.read_token(hook.ack_path("cc-1")) == token


def test_wake_hook_that_cannot_ack_does_not_wake(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")
    peer_send(server, "laptop/api", "hello")
    hook.ack_path("cc-1").mkdir()  # the ack cannot be written over a folder
    r = run_hook(home, changed(), "--wake")
    assert (r.returncode, r.stderr) == (0, "")
    assert "FileChanged" in (home / ".cache" / "kampung" / "hooks.log").read_text()


def test_wake_hook_wakes_when_the_peek_outlasts_the_deadline(
    home: Path,
    server: LiveServer,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")
    peer_send(server, "laptop/api", "hello")
    monkeypatch.setattr(hook, "WAKE_DEADLINE", 0.3)
    monkeypatch.setattr(hook, "peek_for_wake", lambda *a, **k: time.sleep(3))
    assert hook.main(["--wake"], io.StringIO(json.dumps(changed()))) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", hook.WAKE_BLIND_REASON + "\n")


def test_wake_is_not_lost_when_the_worker_stalls_after_the_peek(
    home: Path,
    server: LiveServer,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")

    class Stalls:
        def format(self, **k: object) -> str:
            time.sleep(3)
            return "late"

    monkeypatch.setattr(hook, "WAKE_DEADLINE", 0.3)
    monkeypatch.setattr(hook, "peek_for_wake", lambda *a, **k: {"wakeable": 1})
    monkeypatch.setattr(hook, "STOP_BLOCK_REASON", Stalls())
    assert hook.main(["--wake"], io.StringIO(json.dumps(changed()))) == 2
    assert capsys.readouterr().err == hook.WAKE_BLIND_REASON + "\n"


def test_a_wake_marker_in_the_hook_input_is_ignored(
    home: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(hook, "HOOK_DEADLINE", 0.3)
    monkeypatch.setitem(hook.HANDLERS, "FileChanged", lambda *a: time.sleep(3))
    forged = {**changed(), "_kampung_wake_pending": hook.WAKE_BLIND_REASON}
    assert hook.main([], io.StringIO(json.dumps(forged))) == 0
    assert capsys.readouterr().err == ""


def test_late_peek_does_not_wake_twice(
    home: Path,
    server: LiveServer,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")
    monkeypatch.setattr(hook, "WAKE_DEADLINE", 0.3)

    def slow(*a: object, **k: object) -> dict[str, object]:
        time.sleep(0.5)
        return {"wakeable": 1}

    monkeypatch.setattr(hook, "peek_for_wake", slow)
    assert hook.main(["--wake"], io.StringIO(json.dumps(changed()))) == 2
    time.sleep(0.7)  # the worker finishes after main has decided
    assert capsys.readouterr().err == hook.WAKE_BLIND_REASON + "\n"


def test_other_hooks_keep_the_short_deadline(
    home: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(hook, "HOOK_DEADLINE", 0.3)
    monkeypatch.setitem(hook.HANDLERS, "FileChanged", lambda *a: time.sleep(5))
    started = time.monotonic()
    assert hook.main([], io.StringIO(json.dumps(changed()))) == 0
    assert time.monotonic() - started < 2
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("name", ["CwdChanged", "FileChanged"])
def test_keep_watch_hooks_return_the_wake_file_without_a_server_call(
    home: Path, repo: Path, name: str
) -> None:
    httpd, hits = scripted_server(200)
    try:
        write_config(home, f"http://127.0.0.1:{httpd.server_port}", "kmp_x")
        hook.ensure_wake_file("cc-1")
        r = run_hook(home, event(name, file_path="/elsewhere/.env", cwd=str(repo)))
    finally:
        httpd.shutdown()
    assert r.returncode == 0 and hits == []
    assert json.loads(r.stdout) == {
        "hookSpecificOutput": {
            "hookEventName": name,
            "watchPaths": [str(hook.wake_path("cc-1"))],
        }
    }


def test_the_plain_file_changed_hook_never_wakes(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, changed())  # the wake file changed, but no --wake
    assert r.returncode == 0 and "watchPaths" in r.stdout
    assert not hook.ack_path("cc-1").exists()


@pytest.mark.parametrize("name", ["CwdChanged", "FileChanged"])
def test_keep_watch_hooks_print_nothing_without_a_wake_file(
    home: Path, server: LiveServer, name: str
) -> None:
    r = run_hook(home, event(name, file_path="/elsewhere/.env"))
    assert (r.returncode, r.stdout) == (0, "") and not hook.wake_dir().exists()


def test_codex_never_wakes_through_the_file_hook(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start_idle(home, repo)
    hook.write_wake_token("cc-1")
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, changed(), "--wake", "--agent", "codex")
    assert r.returncode == 0 and not hook.ack_path("cc-1").exists()


# Branch refresh -------------------------------------------------------------


def _set_head(repo: Path, branch: str) -> None:
    (repo / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n")


def _branch(server: LiveServer) -> object:
    return db_query(server, "SELECT branch FROM sessions")[0][0]


def _set_branch(server: LiveServer, value: str) -> None:
    db_query(server, "UPDATE sessions SET branch = ?", value)


def test_user_prompt_sends_registered_folders_branch(
    home: Path, server: LiveServer, repo: Path, tmp_path: Path
) -> None:
    _set_head(repo, "a")
    start(home, repo)
    _set_head(repo, "b")
    other = git_repo(tmp_path, "blog")
    _set_head(other, "not-this-one")
    r = run_hook(home, event("UserPromptSubmit", cwd=str(other), prompt="hi"))
    assert r.returncode == 0, r.stderr
    assert _branch(server) == "b"
    assert hook.read_session_file("cc-1")["branch_sent"] == "b"  # type: ignore[index]


def test_wake_prompt_sends_no_branch(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    _set_branch(server, "sentinel")
    _set_head(repo, "c")
    prompt = f"{hook.TASK_PREFIX} mail"
    run_hook(home, event("UserPromptSubmit", cwd=str(repo), prompt=prompt))
    assert _branch(server) == "sentinel"


def test_stop_sends_branch_only_when_changed(
    home: Path, server: LiveServer, repo: Path
) -> None:
    _set_head(repo, "a")
    start(home, repo)
    _set_branch(server, "sentinel")
    r = run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=False))
    assert r.returncode == 0 and r.stdout == "", r.stderr
    assert _branch(server) == "sentinel"  # unchanged since register: not sent
    _set_head(repo, "fix/a&b#c")
    run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=False))
    assert _branch(server) == "fix/a&b#c"
    data = hook.read_session_file("cc-1")
    assert data is not None and data["branch_sent"] == "fix/a&b#c"


def test_stop_sends_once_for_a_0_5_session_file(
    home: Path, server: LiveServer, repo: Path
) -> None:
    _set_head(repo, "develop")
    start(home, repo)
    data = hook.read_session_file("cc-1")
    assert data is not None
    del data["branch_sent"]
    hook.write_session_file("cc-1", data)
    _set_branch(server, "sentinel")
    run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=False))
    assert _branch(server) == "develop"
    _set_branch(server, "sentinel")
    run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=False))
    assert _branch(server) == "sentinel"


def test_stop_still_blocks_when_wakeable_with_branch(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    _set_head(repo, "feature/y")
    peer_send(server, "laptop/api", "hello")
    r = run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=False))
    assert json.loads(r.stdout) == {"decision": "block", "reason": BLOCK_REASON}
    assert _branch(server) == "feature/y"


def test_stop_with_an_old_server_keeps_sending_the_branch(
    home: Path, repo: Path
) -> None:
    httpd, hits = scripted_server(200)
    write_config(home, f"http://127.0.0.1:{httpd.server_address[1]}", "kmp_x")
    _set_head(repo, "feature/z")
    hook.write_session_file("cc-1", {"session": "1", "ancestors": [], "cwd": str(repo)})
    for _ in range(2):
        run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=False))
    httpd.shutdown()
    assert hits == ["GET /v1/sessions/1/peek?branch=feature%2Fz"] * 2
    data = hook.read_session_file("cc-1")
    assert data is not None and "branch_sent" not in data


def test_user_prompt_says_nothing_about_a_summary(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    r = run_hook(home, event("UserPromptSubmit", prompt="hi"))
    assert r.returncode == 0 and r.stdout == ""


def _tool(name: str, given: object, **more: object) -> dict[str, object]:
    return event("PostToolUse", tool_name=name, tool_input=given, **more)


@pytest.mark.parametrize(
    ("name", "given", "step"),
    [
        (
            "Bash",
            {"command": "pytest -q", "description": "Run the tests"},
            "Run the tests",
        ),
        (
            "Agent",
            {"description": "Reformat backlog", "prompt": "..."},
            "Reformat backlog",
        ),
        (
            "Edit",
            {"file_path": "/w/api/src/hook.py", "old_string": "a"},
            "editing hook.py",
        ),
        ("Write", {"file_path": "C:\\w\\notes.md"}, None),
        ("Read", {"file_path": "/w/api/README.md"}, "reading README.md"),
        ("Bash", {"command": "export TOKEN=abc && deploy"}, "running export, deploy"),
        (
            "Bash",
            {"command": "API_KEY=sk-123 ./bin/release --token=x"},
            "running release",
        ),
        (
            "Bash",
            {"command": "printf 'x' > a.py\npython3 a.py\nprintf 'y' > a.py"},
            "running printf, python3",
        ),
        (
            "Bash",
            {"command": "sudo -E env A=1 /opt/secret-proj/tool | grep x | wc -l; ls"},
            "running tool, grep, wc",
        ),
        ("Bash", {"command": "$(cat ~/.token)"}, "running cat"),
        (
            "Bash",
            {"command": 'curl --user "alice:x;Hunter2Battery" https://h'},
            "running curl",
        ),
        (
            "Bash",
            {"command": "echo 'a | Hunter2Battery' && git push"},
            "running echo, git",
        ),
        ("Bash", {"command": "echo hi > Hunter2Battery; ls"}, "running echo, ls"),
        ("Bash", {"command": 'echo "unclosed; Hunter2Battery'}, None),
        (
            "PowerShell",
            {"command": 'Write-Host "a;Hunter2Battery"; Get-Item C:\\w'},
            "running Write-Host, Get-Item",
        ),
        ("Bash", {"command": 'printf "%s" ";" Hunter2Battery'}, "running printf"),
        ("Bash", {"command": "printf %s \\| Hunter2Battery"}, "running printf"),
        ("Bash", {"command": "cat <<'EOF'\n/p/Hunter2Battery\nEOF"}, "running cat"),
        ("Bash", {"command": "echo ok # ; /p/Hunter2Battery"}, "running echo"),
        ("Bash", {"command": "echo $(true) /p/Hunter2Battery"}, "running echo, true"),
        ("Bash", {"command": "env -u Hunter2Battery echo ok"}, None),
        ("Bash", {"command": "sudo -u Hunter2Battery git push"}, None),
        (
            "PowerShell",
            {"command": "Write-Host a`;Hunter2Battery"},
            "running Write-Host",
        ),
        (
            "PowerShell",
            {"command": '$Hunter2Battery = "v"; Get-Date'},
            "running Get-Date",
        ),
        ("Bash", {"command": "Hunter2Battery"}, None),
        (
            "PowerShell",
            {"command": "get-childitem . | select-object Name"},
            "running Get-ChildItem, Select-Object",
        ),
        ("Bash", {"command": "echo $(true) /p/git"}, "running echo, true"),
        ("Bash", {"command": "./audit.sh /p/git"}, None),
        (
            "PowerShell",
            {"command": "$password = 'Get-Coffee'; Get-Date"},
            "running Get-Date",
        ),
        ("PowerShell", {"command": '$source = "v"; Get-Date'}, "running Get-Date"),
        ("Bash", {"command": "printf '%s' ';' /p/New-Acquisition"}, "running printf"),
        ("Grep", {"pattern": "secret"}, None),
        ("mcp__kampung__send", {"to": "x", "body": "y", "description": "z"}, None),
        (
            "apply_patch",
            {"input": "*** Begin Patch\n*** Update File: src/app.py\n"},
            "editing app.py",
        ),
        ("Bash", {"description": "two\nlines\there"}, "two lines here"),
        ("Bash", {"description": "x" * 120}, "x" * 80),
    ],
)
def test_step_from_tool(
    name: str, given: object, step: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PATH differs per machine; these stand in for the programs installed here.
    here = {"pytest", "deploy", "release", "python3", "tool", "grep", "wc", "ls"}
    here |= {"cat", "curl", "git", "id", "cd", "echo", "export", "printf", "true"}
    here |= {"Write-Host", "Get-Item", "Get-Date", "Get-ChildItem", "Select-Object"}
    monkeypatch.setattr(hook, "is_program", lambda name: name in here)
    got = hook.step_from_tool(_tool(name, given))
    if name == "Write":
        assert got is not None and got.startswith("editing ")
    else:
        assert got == step


def test_only_a_real_program_counts() -> None:
    assert hook.is_program("cd") and hook.is_program("Get-ChildItem")
    assert hook.is_program(Path(sys.executable).name)
    assert not hook.is_program("Hunter2Battery")
    assert not hook.is_program("New-Acquisition")  # cmdlet-shaped, not a cmdlet


def test_a_long_command_searches_path_only_a_few_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    looked: list[str] = []
    monkeypatch.setattr(hook, "is_program", lambda n: looked.append(n) or False)
    hook.programs_in("; ".join(f"Tok{i}" for i in range(5000)))
    assert len(looked) == 10


def test_a_step_rides_on_the_next_peek_and_shows_to_peers(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    given = {"command": "uv run pytest", "description": "Run the client test suite"}
    run_hook(home, _tool("Bash", given))
    data = hook.read_session_file("cc-1")
    assert data is not None and data["now"] == "Run the client test suite"
    sid = int(str(data["session"]))
    assert db_query(server, "SELECT activity FROM sessions WHERE id = ?", sid) == [
        ("Run the client test suite",)
    ]
    data = hook.read_session_file("cc-1")
    assert data is not None and data["now_sent"] == "Run the client test suite"


def test_a_step_waiting_for_the_nudge_interval_goes_with_the_stop_peek(
    home: Path, server: LiveServer, repo: Path
) -> None:
    start(home, repo)
    run_hook(home, _tool("Bash", {"description": "First step"}))  # peeks, sends
    run_hook(home, _tool("Edit", {"file_path": str(repo / "app.py")}))  # too soon
    sid = int(str(hook.read_session_file("cc-1")["session"]))  # type: ignore[index]
    assert db_query(server, "SELECT activity FROM sessions WHERE id = ?", sid) == [
        ("First step",)
    ]
    run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=False))
    assert db_query(server, "SELECT activity FROM sessions WHERE id = ?", sid) == [
        ("editing app.py",)
    ]


def test_a_woken_turn_sends_its_last_step_at_stop(
    home: Path, server: LiveServer, repo: Path
) -> None:
    # A turn started by idle wake reaches Stop with stop_hook_active true.
    start(home, repo)
    run_hook(home, _tool("Bash", {"description": "First step"}))  # peeks, sends
    run_hook(home, _tool("Edit", {"file_path": str(repo / "app.py")}))  # too soon
    r = run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=True))
    assert r.returncode == 0 and r.stdout == "", r.stderr
    sid = int(str(hook.read_session_file("cc-1")["session"]))  # type: ignore[index]
    assert db_query(server, "SELECT activity FROM sessions WHERE id = ?", sid) == [
        ("editing app.py",)
    ]


def test_a_woken_turn_sends_a_branch_change_at_stop(
    home: Path, server: LiveServer, repo: Path
) -> None:
    _set_head(repo, "a")
    start(home, repo)
    _set_branch(server, "sentinel")
    _set_head(repo, "fix/a&b#c")
    r = run_hook(home, event("Stop", cwd=str(repo), stop_hook_active=True))
    assert r.returncode == 0 and r.stdout == "", r.stderr
    assert _branch(server) == "fix/a&b#c"


def test_a_woken_stop_with_the_server_down_fails_open(home: Path) -> None:
    write_config(home, "http://127.0.0.1:9", "kmp_x")
    hook.write_session_file("cc-1", {"session": "1", "ancestors": []})
    r = run_hook(home, event("Stop", stop_hook_active=True))
    assert r.returncode == 0 and r.stdout == ""
