import io
import json
import threading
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


def test_unknown_tool_input_posts_a_tool_call(posts: Posts) -> None:
    ask("PermissionRequest", "mcp__other__thing", {"x": 1})
    assert posts.calls == [("/v1/sessions/7/waiting", {"what": "a tool call"})]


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


@pytest.mark.parametrize("name", ["Stop", "UserPromptSubmit"])
def test_stop_and_user_prompt_remove_all_and_post_null(
    posts: Posts, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    ask("PermissionRequest", "Bash", bash("First"))
    ask("PermissionRequest", "Bash", bash("Second"))
    posts.calls.clear()
    ask(name, "", None)
    assert hook.open_dialogs(SID) == []
    assert ("/v1/sessions/7/waiting", {"what": None}) in posts.calls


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
