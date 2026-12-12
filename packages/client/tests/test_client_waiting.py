import io
import json
import threading
import time
import types
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from client_testlib import run_hook, write_config
from kampung_client import hook

SID = "cc-1"


class Posts:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object] | None]] = []

    def __call__(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        timeout: float = 2.0,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        self.calls.append((path, body))
        return 200, {}


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch, home: Path) -> Posts:
    fake = Posts()
    monkeypatch.setattr(hook, "api", fake)
    write_config(home, "http://127.0.0.1:1", "k")
    hook.write_session_file(SID, {"session": "7", "mailbox": "laptop/api"})
    return fake


def ask(name: str, tool: str, tool_input: object, *args: str) -> None:
    event = {
        "hook_event_name": name,
        "session_id": SID,
        "tool_name": tool,
        "tool_input": tool_input,
    }
    hook.main(list(args), stdin=io.StringIO(json.dumps(event)))


def bash(description: str) -> dict[str, object]:
    return {"command": "make deploy", "description": description}


def test_permission_request_writes_a_dialog_and_posts_its_description(
    posts: Posts, capsys: pytest.CaptureFixture[str]
) -> None:
    ask("PermissionRequest", "Bash", bash("Deploy staging"))
    assert len(list(hook.waiting_dir(SID).glob("*.json"))) == 1
    assert posts.calls == [("/v1/sessions/7/waiting", {"what": "Deploy staging"})]
    assert capsys.readouterr().out == ""


def test_permission_request_never_sends_the_command(posts: Posts, home: Path) -> None:
    secret = "curl -H 'Authorization: Bearer sk-live-abc' https://x"
    ask("PermissionRequest", "Bash", {"command": secret})
    assert posts.calls == [("/v1/sessions/7/waiting", {"what": "running curl"})]
    assert "sk-live-abc" not in json.dumps(posts.calls)
    for f in hook.waiting_dir(SID).iterdir():
        assert "sk-live-abc" not in f.read_text()


def test_an_mcp_tool_posts_its_name(posts: Posts) -> None:
    ask("PermissionRequest", "mcp__other__thing", {"x": 1})
    assert posts.calls == [("/v1/sessions/7/waiting", {"what": "using other thing"})]


def test_a_builtin_tool_without_input_posts_its_name(posts: Posts) -> None:
    ask("PermissionRequest", "WebFetch", {"url": "https://example.com/secret"})
    assert posts.calls == [("/v1/sessions/7/waiting", {"what": "using WebFetch"})]
    assert "secret" not in json.dumps(posts.calls)


def test_a_dialog_with_no_tool_name_posts_a_tool_call(posts: Posts) -> None:
    ask("PermissionRequest", "", {})
    assert posts.calls == [("/v1/sessions/7/waiting", {"what": "a tool call"})]


@pytest.mark.parametrize(
    ("tool", "expected"),
    [
        ("mcp__kampung__inbox", "using kampung inbox"),
        (
            "mcp__claude_ai_Atlassian_MCP__getJiraIssue",
            "using claude_ai_Atlassian_MCP getJiraIssue",
        ),
        ("mcp__a__b__c", "using a b__c"),
        ("mcp__foo", "using foo"),
        ("mcp__foo__", "using foo"),
        ("mcp__", None),
        ("mcp____x", None),
        ("WebFetch", "using WebFetch"),
        ("", None),
        ("Web\x00Fetch\nX", "using WebFetch X"),
        ("\x00", None),
        ("\x00\x01 \x7f", None),
    ],
)
def test_tool_label(tool: str, expected: str | None) -> None:
    assert hook.tool_label(tool) == expected


def test_tool_label_is_capped() -> None:
    label = hook.tool_label("T" * 200)
    assert label is not None and len(label) == hook.MAX_NOW_CHARS


def test_now_step_still_skips_mcp_tools() -> None:
    event = {"tool_name": "mcp__kampung__inbox", "tool_input": {}}
    assert hook.step_from_tool(event) is None


def test_codex_permission_request_is_a_noop(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("Deploy"), "--agent", "codex")
    assert not hook.waiting_dir(SID).exists()
    assert posts.calls == []


def test_post_tool_use_removes_only_the_matching_dialog(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("First"))
    ask("PermissionRequest", "Bash", bash("Second"))
    posts.calls.clear()
    ask("PostToolUse", "Bash", bash("Second"))
    assert [d["text"] for d in hook.open_dialogs(SID)] == ["First"]
    waits = [c for c in posts.calls if c[0].endswith("/waiting")]
    assert waits == [("/v1/sessions/7/waiting", {"what": "First"})]


def prompt(text: str) -> None:
    event = {"hook_event_name": "UserPromptSubmit", "session_id": SID, "prompt": text}
    hook.main([], stdin=io.StringIO(json.dumps(event)))


def test_stop_removes_all_and_posts_null(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("First"))
    ask("PermissionRequest", "Bash", bash("Second"))
    posts.calls.clear()
    ask("Stop", "", None)
    assert hook.open_dialogs(SID) == []
    assert ("/v1/sessions/7/waiting", {"what": None}) in posts.calls


def test_a_wake_prompt_removes_all_and_posts_null(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("First"))
    posts.calls.clear()
    prompt(hook.WAKE_PREFIX + " mail")
    assert hook.open_dialogs(SID) == []
    assert ("/v1/sessions/7/waiting", {"what": None}) in posts.calls


def test_a_typed_prompt_removes_all_without_a_waiting_post(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("First"))
    assert (hook.waiting_dir(SID) / ".posted").exists()
    posts.calls.clear()
    prompt("go on")
    assert hook.open_dialogs(SID) == []
    assert not (hook.waiting_dir(SID) / ".posted").exists()
    assert [c[0] for c in posts.calls] == ["/v1/sessions/7/human-turn"]


def test_sync_records_what_it_posted(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("Deploy staging"))
    posted = json.loads((hook.waiting_dir(SID) / ".posted").read_text())
    assert posted == {"what": "Deploy staging"}
    assert [d["text"] for d in hook.open_dialogs(SID)] == ["Deploy staging"]
    ask("PostToolUse", "Bash", bash("Deploy staging"))
    assert not (hook.waiting_dir(SID) / ".posted").exists()


def test_a_refused_post_is_logged_and_not_recorded(
    monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    write_config(home, "http://127.0.0.1:1", "k")
    hook.write_session_file(SID, {"session": "7"})
    monkeypatch.setattr(hook, "api", lambda *a, **k: (429, {"error": "slow down"}))
    ask("PermissionRequest", "Bash", bash("Deploy staging"))
    assert hook._posted(SID) != "Deploy staging"
    log = (hook.cache_dir() / "hooks.log").read_text().splitlines()
    assert len(log) == 1 and "HTTP 429" in log[0] and "/waiting" in log[0]


def test_a_subagent_dialog_reads_the_subagent_transcript(
    posts: Posts, tmp_path: Path
) -> None:
    main = tmp_path / "abc.jsonl"
    event = {
        "hook_event_name": "PermissionRequest",
        "session_id": SID,
        "tool_name": "Bash",
        "tool_input": bash("Deploy"),
        "transcript_path": str(main),
        "agent_id": "a1b2",
    }
    hook.main([], stdin=io.StringIO(json.dumps(event)))
    (dialog,) = hook.open_dialogs(SID)
    expected = tmp_path / "abc" / "subagents" / "agent-a1b2.jsonl"
    assert dialog["transcript_path"] == str(expected)
    expected.parent.mkdir(parents=True)
    use = {"type": "tool_use", "id": "t1", "name": "Bash", "input": bash("Deploy")}
    done = {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
    expected.write_text(
        json.dumps({"type": "assistant", "message": {"content": [use]}})
        + "\n"
        + json.dumps({"type": "user", "message": {"content": [done]}})
        + "\n"
    )
    assert hook.reconcile_waiting(SID, time.time()) is True


def test_a_main_dialog_keeps_the_main_transcript(posts: Posts, tmp_path: Path) -> None:
    event = {
        "hook_event_name": "PermissionRequest",
        "session_id": SID,
        "tool_name": "Bash",
        "tool_input": bash("Deploy"),
        "transcript_path": str(tmp_path / "abc.jsonl"),
    }
    hook.main([], stdin=io.StringIO(json.dumps(event)))
    (dialog,) = hook.open_dialogs(SID)
    assert dialog["transcript_path"] == str(tmp_path / "abc.jsonl")


class WaitingFails(Posts):
    """Peeks report one new message; every waiting post fails."""

    def __call__(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        timeout: float = 2.0,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        self.calls.append((path, body))
        if path.endswith("/waiting"):
            raise hook.HttpStatusError(f"POST {path}: HTTP 500", 500)
        if "/peek" in path:
            return 200, {"wakeable": 1, "newest": "m1"}
        return 200, {}


@pytest.fixture
def failing(monkeypatch: pytest.MonkeyPatch, home: Path) -> WaitingFails:
    fake = WaitingFails()
    monkeypatch.setattr(hook, "api", fake)
    write_config(home, "http://127.0.0.1:1", "k")
    hook.write_session_file(SID, {"session": "7", "mailbox": "laptop/api"})
    return fake


def _run(event: dict[str, object], argv: list[str] | None = None) -> tuple[int, str]:
    out = io.StringIO()
    import contextlib

    with contextlib.redirect_stdout(out):
        code = hook.main(argv or [], stdin=io.StringIO(json.dumps(event)))
    return code, out.getvalue()


def test_a_failing_waiting_post_keeps_the_nudge(failing: WaitingFails) -> None:
    hook.open_dialog(SID, {"tool_name": "Bash", "tool_input": bash("Deploy")})
    code, out = _run(
        {
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "tool_name": "Bash",
            "tool_input": bash("Deploy"),
        }
    )
    assert code == 0
    context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "1 Kampung message" in context
    paths = [c[0] for c in failing.calls]
    assert any("/peek" in p for p in paths) and paths[-1].endswith("/waiting")
    assert hook.open_dialogs(SID) == []


def test_a_failing_waiting_post_keeps_the_stop_block(failing: WaitingFails) -> None:
    hook.open_dialog(SID, {"tool_name": "Bash", "tool_input": bash("Deploy")})
    code, out = _run({"hook_event_name": "Stop", "session_id": SID})
    assert code == 0
    assert json.loads(out)["decision"] == "block"
    paths = [c[0] for c in failing.calls]
    assert any("/peek" in p for p in paths) and paths[-1].endswith("/waiting")


class WaitingHangs(Posts):
    """Peeks answer `peek`; every waiting post blocks until `release` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.peek: dict[str, object] = {"wakeable": 1, "newest": "m1"}
        self.release = threading.Event()

    def __call__(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        timeout: float = 2.0,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        self.calls.append((path, body))
        if path.endswith("/waiting"):
            self.release.wait(10)
            return 200, {}
        if "/peek" in path:
            return 200, self.peek
        return 200, {}


@pytest.fixture
def hanging(monkeypatch: pytest.MonkeyPatch, home: Path) -> Iterator[WaitingHangs]:
    fake = WaitingHangs()
    monkeypatch.setattr(hook, "api", fake)
    # Long enough that a loaded machine still reaches the waiting post.
    monkeypatch.setattr(hook, "HOOK_DEADLINE", 1.5)
    write_config(home, "http://127.0.0.1:1", "k")
    hook.write_session_file(SID, {"session": "7", "mailbox": "laptop/api"})
    hook.open_dialog(SID, {"tool_name": "Bash", "tool_input": bash("Deploy")})
    yield fake
    fake.release.set()


def _lines(out: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in out.strip().splitlines()]


def test_a_hanging_waiting_post_keeps_the_stop_block(hanging: WaitingHangs) -> None:
    code, out = _run({"hook_event_name": "Stop", "session_id": SID})
    assert code == 0
    lines = _lines(out)
    assert len(lines) == 1 and lines[0]["decision"] == "block"
    assert any(c[0].endswith("/waiting") for c in hanging.calls)


def test_a_hanging_waiting_post_keeps_the_nudge(hanging: WaitingHangs) -> None:
    event = {
        "hook_event_name": "PostToolUse",
        "session_id": SID,
        "tool_name": "Bash",
        "tool_input": bash("Deploy"),
    }
    code, out = _run(event)
    assert code == 0
    lines = _lines(out)
    assert len(lines) == 1
    context = lines[0]["hookSpecificOutput"]
    assert isinstance(context, dict)
    assert "1 Kampung message" in str(context["additionalContext"])
    assert any(c[0].endswith("/waiting") for c in hanging.calls)


def test_a_hanging_waiting_post_never_blocks_twice(hanging: WaitingHangs) -> None:
    event = {"hook_event_name": "Stop", "session_id": SID, "stop_hook_active": True}
    assert _run(event) == (0, "")


def test_a_hanging_waiting_post_with_no_mail_prints_nothing(
    hanging: WaitingHangs,
) -> None:
    hanging.peek = {"wakeable": 0}
    assert _run({"hook_event_name": "Stop", "session_id": SID}) == (0, "")


@pytest.fixture
def turns_ended(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ended: list[str] = []
    monkeypatch.setattr(hook, "end_turn", ended.append)
    return ended


def test_a_codex_stop_past_the_deadline_keeps_a_blocked_turn(
    hanging: WaitingHangs, turns_ended: list[str]
) -> None:
    code, out = _run(
        {"hook_event_name": "Stop", "session_id": SID}, ["--agent", "codex"]
    )
    assert code == 0 and _lines(out)[0]["decision"] == "block"
    assert turns_ended == []


def test_a_codex_stop_past_the_deadline_without_a_block_ends_the_turn(
    hanging: WaitingHangs, turns_ended: list[str]
) -> None:
    event = {"hook_event_name": "Stop", "session_id": SID, "stop_hook_active": True}
    assert _run(event, ["--agent", "codex"]) == (0, "")
    assert turns_ended and set(turns_ended) == {SID}


def test_a_result_saved_after_the_deadline_is_not_printed(
    hanging: WaitingHangs,
    turns_ended: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline path decides once: a Codex turn it ends gets no block, even
    if the still-running handler saves one a moment later."""
    seen: list[dict[str, object]] = []
    release = threading.Event()

    def stuck(event: dict[str, object], clock: object) -> None:
        seen.append(event)
        release.wait(10)

    def end_turn(sid: str) -> None:
        turns_ended.append(sid)
        seen[0]["_kampung_output"] = {"decision": "block", "reason": "late"}

    monkeypatch.setitem(hook.HANDLERS, "Stop", stuck)
    monkeypatch.setattr(hook, "end_turn", end_turn)
    try:
        event = {"hook_event_name": "Stop", "session_id": SID}
        assert _run(event, ["--agent", "codex"]) == (0, "")
        assert turns_ended == [SID]
    finally:
        release.set()


def test_no_dialogs_no_request(posts: Posts) -> None:
    hook.waiting_dir(SID).mkdir(parents=True)
    ask("Stop", "", None)
    assert not [c for c in posts.calls if c[0].endswith("/waiting")]


def test_session_end_removes_the_directory(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("First"))
    ask("SessionEnd", "", None)
    assert not hook.waiting_dir(SID).exists()


def test_sync_retries_once_when_the_newest_changes(
    monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    hook.write_session_file(SID, {"session": "7"})
    calls: list[object] = []

    def fake(
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        timeout: float = 2.0,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        assert body is not None
        calls.append(body["what"])
        if len(calls) == 1:
            hook.open_dialog(
                SID,
                {"tool_name": "Bash", "tool_input": bash("Newer")},  # type: ignore
            )
        return 200, {}

    monkeypatch.setattr(hook, "api", fake)
    hook.open_dialog(
        SID, {"tool_name": "Bash", "tool_input": bash("Older")}  # type: ignore
    )
    hook.sync_waiting(SID, hook._Clock(5))
    assert calls == ["Older", "Newer"]


def test_a_404_never_registers(home: Path) -> None:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(f"POST {self.path}")
            data = b'{"error": "unknown session"}'
            self.send_response(404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    write_config(home, f"http://127.0.0.1:{server.server_port}", "k")
    hook.write_session_file(SID, {"session": "7", "mailbox": "laptop/api"})
    r = run_hook(
        home,
        {
            "hook_event_name": "PermissionRequest",
            "session_id": SID,
            "tool_name": "Bash",
            "tool_input": bash("Deploy"),
        },
    )
    server.shutdown()
    assert r.returncode == 0 and r.stdout == ""
    assert seen == ["POST /v1/sessions/7/waiting"]


def ask_sub(tool_input: object, agent_id: str = "ag1") -> None:
    event = {
        "hook_event_name": "PermissionRequest",
        "session_id": SID,
        "tool_name": "Bash",
        "tool_input": tool_input,
        "agent_id": agent_id,
    }
    hook.main([], stdin=io.StringIO(json.dumps(event)))


def test_dialog_files_record_the_agent_id(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("Main"))
    ask_sub(bash("Sub"))
    by_text = {d["text"]: d.get("agent_id") for d in hook.open_dialogs(SID)}
    assert by_text == {"Main": None, "Sub": "ag1"}


def test_stop_leaves_a_subagent_dialog_and_posts_no_null(posts: Posts) -> None:
    ask_sub(bash("Sub"))
    posts.calls.clear()
    ask("Stop", "", None)
    assert [d["text"] for d in hook.open_dialogs(SID)] == ["Sub"]
    assert ("/v1/sessions/7/waiting", {"what": None}) not in posts.calls
    assert [c for c in posts.calls if c[0].endswith("/waiting")] == []


def test_stop_removes_the_main_dialog_and_posts_the_subagent_text(
    posts: Posts,
) -> None:
    ask_sub(bash("Sub"))
    ask("PermissionRequest", "Bash", bash("Main"))
    posts.calls.clear()
    ask("Stop", "", None)
    assert [d["text"] for d in hook.open_dialogs(SID)] == ["Sub"]
    waiting = [c for c in posts.calls if c[0].endswith("/waiting")]
    assert waiting == [("/v1/sessions/7/waiting", {"what": "Sub"})]


def test_a_typed_prompt_keeps_a_subagent_dialog_and_reposts_it(posts: Posts) -> None:
    ask_sub(bash("Sub"))
    ask("PermissionRequest", "Bash", bash("Main"))
    posts.calls.clear()
    prompt("go on")
    assert [d["text"] for d in hook.open_dialogs(SID)] == ["Sub"]
    assert [c[0] for c in posts.calls] == [
        "/v1/sessions/7/human-turn",
        "/v1/sessions/7/waiting",
    ]
    assert posts.calls[-1][1] == {"what": "Sub"}


def test_a_wake_prompt_keeps_a_subagent_dialog(posts: Posts) -> None:
    ask_sub(bash("Sub"))
    posts.calls.clear()
    prompt(hook.WAKE_PREFIX + " mail")
    assert [d["text"] for d in hook.open_dialogs(SID)] == ["Sub"]
    assert ("/v1/sessions/7/waiting", {"what": None}) not in posts.calls


def test_a_legacy_dialog_without_agent_id_counts_as_main(posts: Posts) -> None:
    ask("PermissionRequest", "Bash", bash("Old"))
    for f in hook.waiting_dir(SID).glob("*.json"):
        data = json.loads(f.read_text())
        data.pop("agent_id", None)
        f.write_text(json.dumps(data))
    posts.calls.clear()
    ask("Stop", "", None)
    assert hook.open_dialogs(SID) == []
    assert ("/v1/sessions/7/waiting", {"what": None}) in posts.calls


def test_identical_calls_by_two_agents_are_two_dialogs(posts: Posts) -> None:
    for agent in ("a1", "a2"):
        hook.open_dialog(
            "cc-1",
            {"tool_name": "Bash", "tool_input": {"command": "x"}, "agent_id": agent},
        )
    assert len(hook.open_dialogs("cc-1")) == 2
    done = {
        "session_id": "cc-1",
        "tool_name": "Bash",
        "tool_input": {"command": "x"},
        "agent_id": "a1",
    }
    assert hook._close_finished(done) is True
    assert [d["agent_id"] for d in hook.open_dialogs("cc-1")] == ["a2"]


def test_a_failed_repost_after_a_typed_prompt_is_forgotten_as_posted(
    posts: Posts, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask_sub(bash("Sub"))

    def refused(method: str, path: str, *args: object, **kwargs: object) -> object:
        return (429, {}) if path.endswith("/waiting") else (200, {})

    monkeypatch.setattr(hook, "api", refused)
    prompt("go on")
    # The server cleared its state, so the record must not claim it still has it.
    assert hook._posted(SID) != "Sub"


def test_a_clear_that_fails_after_a_lost_answer_is_still_owed(
    posts: Posts, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lost(*args: object, **kwargs: object) -> object:
        raise hook.HookError("timed out")  # the server may have saved it

    monkeypatch.setattr(hook, "api", lost)
    ask("PermissionRequest", "Bash", bash("Deploy"))
    ask("PostToolUse", "Bash", bash("Deploy"))
    monkeypatch.setattr(hook, "api", posts)
    posts.calls.clear()
    hook.reconcile_waiting(SID, time.time())
    assert ("/v1/sessions/7/waiting", {"what": None}) in posts.calls


def test_a_worker_that_starts_late_cannot_change_the_decision(
    hanging: WaitingHangs,
    turns_ended: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loaded machine can start the handler's thread after the deadline. It
    must still hold the event it was given, not main's private copy."""
    seen: list[dict[str, object]] = []
    started = threading.Event()

    class LateThread(threading.Thread):
        def start(self) -> None:
            self.join = lambda timeout=None: None  # the deadline passes first

    def handler(event: dict[str, object], clock: object) -> None:
        seen.append(event)
        started.set()

    workers: list[threading.Thread] = []

    def make(**kwargs: object) -> threading.Thread:
        worker = LateThread(**kwargs)  # type: ignore[arg-type]
        worker.is_alive = lambda: True  # type: ignore[method-assign]
        workers.append(worker)
        return worker

    def end_turn(sid: str) -> None:
        threading.Thread.start(workers[0])
        started.wait(10)
        seen[0]["_kampung_output"] = {"decision": "block", "reason": "late"}

    monkeypatch.setattr(hook, "threading", types.SimpleNamespace(Thread=make))
    monkeypatch.setitem(hook.HANDLERS, "Stop", handler)
    monkeypatch.setattr(hook, "end_turn", end_turn)
    event = {"hook_event_name": "Stop", "session_id": SID}
    assert _run(event, ["--agent", "codex"]) == (0, "")


def test_a_full_disk_cannot_hide_a_subagent_dialog_from_the_reconcile(
    posts: Posts, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask_sub(bash("Sub"))

    def full(*args: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(hook, "_write_posted", full)
    prompt("go on")
    assert hook._posted(SID) != "Sub"
