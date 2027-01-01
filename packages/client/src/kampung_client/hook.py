"""Kampung hook script and shared client library. Standard library only.

Claude Code runs this file in place (`kampung-mcp setup` points the hooks at
it), on every hook event, so it must start fast and must never block or break
the agent: every failure is logged and swallowed.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.metadata
import ipaddress
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TextIO, TypedDict, TypeVar

Ancestor = tuple[int, str]

_NAME_BAD = re.compile(r"[^A-Za-z0-9._-]")

HTTP_TIMEOUT = 2.0
HOOK_DEADLINE = 4.0
# The wake hook is async, so nobody waits on it: it may take longer. 0.7 s
# stays for interpreter startup under Claude Code's 5 s hook timeout.
WAKE_DEADLINE = 4.3
WAKE_PEEK_TRIES = 2  # peeks the wake hook makes before it gives up
WAKE_PENDING = (
    "_kampung_wake_pending"  # event key: the wake `main` owes at the deadline
)
NUDGE_INTERVAL = 30.0  # seconds between mid-turn peeks per session
# A Codex turn mark with no hook activity for this long counts as idle: an
# interrupted turn may never fire Stop.
TURN_STALE = 600.0
CHANNEL_PREFIX = "<channel"  # how a Channels push arrives as a UserPromptSubmit
WAKE_PREFIX = "[kampung]"  # how a `codex queue` wake arrives as a UserPromptSubmit
# How a turn Claude Code starts by itself arrives as a UserPromptSubmit: a
# wake from the FileChanged hook, or one of its own background task notices.
TASK_PREFIX = "<task-notification>"
# A wake file with no session file is kept this long: SessionStart creates it
# before the register call writes the session file. Known limit: a session
# whose register failed and that then sat untouched for over a day loses its
# wake file until its next SessionStart.
WAKE_ORPHAN_AGE = 86400.0
AGENTS = ("claude-code", "codex")
CODEX_END_DEADLINE = 2.5  # Codex cancels SessionEnd hooks at 3 s
SESSION_FILE_MAX_AGE = 7 * 86400  # Codex files have no ancestry to sweep by
CODEX_START_CONTEXT = (
    "Kampung is connected. Call the kampung inbox tool once now to check for "
    "peer messages."
)
# The session's latest step ("now"), shown to peers: at most this long, and
# taken only from what the agent wrote for people (a command's description) or
# a file's name, never from a command line, which can carry a secret.
MAX_NOW_CHARS = 80
# The session's name comes from the title its agent shows the person: Claude
# Code's session title in its transcript (re-written every few dozen lines, so
# the tail is enough), Codex's thread name in its session index, or
# KAMPUNG_NAME. Reads are bounded, and any miss means no name.
TRANSCRIPT_TAIL = 64 * 1024
# A dialog's tool call can be a large line (a whole file in a Write), so the
# search for it reads far more than the search for a title does.
DIALOG_TAIL = 4 * 1024 * 1024
CODEX_INDEX_TAIL = 1024 * 1024
MAX_TITLE_CHARS = 200
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)
STOP_REASON = (
    "{n} Kampung message(s) waiting. Call the kampung inbox tool to read them."
)
# Claude Code shows a Stop block to the user as "Stop hook error: <reason>".
STOP_BLOCK_REASON = f"This is mail, not a failure. {STOP_REASON}"
# The wake hook could not ask the server, so it does not know how many.
WAKE_BLIND_REASON = (
    "This is mail, not a failure. Kampung mail may be waiting. "
    "Call the kampung inbox tool to read it."
)
LOG_MAX_BYTES = 1024 * 1024  # hooks.log rolls to hooks.log.1 at this size


class HookError(Exception):
    """Anything that should make a hook give up quietly."""


class Wake(Exception):
    """Raised by the wake hook with the text for the model. `main` prints it
    to stderr and exits 2, which makes Claude Code start a turn."""


class InsecureServerError(HookError):
    """The configured server would get the machine key over plain http."""


class HttpStatusError(HookError):
    """The server answered, with a 5xx."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


# Plain http is only for loopback, whose traffic never leaves the machine.
# Tailscale addresses need --allow-insecure-http: 100.64.0.0/10 is also the
# carrier-grade NAT range, so off Tailscale it can reach a host inside the
# ISP, and a *.ts.net name falls back to public DNS when Tailscale is off.
_PLAIN_HTTP_NETS = tuple(ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128"))


def _plain_http_ok(host: str) -> bool:
    """Checked as written, never resolved: a name's DNS answer can change."""
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in net for net in _PLAIN_HTTP_NETS)


def server_url_problem(url: str, allow_insecure_http: bool = False) -> str | None:
    """Why the machine key must not be sent to `url`, or None if it may."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname  # lower-cased, IPv6 brackets removed
    except ValueError:  # a malformed IPv6 literal
        return f"{url!r} is not a valid server URL."
    if parts.scheme not in ("https", "http") or not host:
        return f"{url!r} is not an https:// or http:// server URL."
    if parts.scheme == "http" and not allow_insecure_http and not _plain_http_ok(host):
        return (
            f"Refusing to send the key over plain http to {host}; use https:// "
            "(see the tls profile), or pass --allow-insecure-http to setup for "
            "a network you trust, such as Tailscale."
        )
    return None


def config_dir() -> Path:
    return Path.home() / ".config" / "kampung"


def cache_dir() -> Path:
    return Path.home() / ".cache" / "kampung"


def sessions_dir() -> Path:
    return cache_dir() / "sessions"


def _read_config() -> dict[str, object]:
    path = config_dir() / "config.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise HookError(f"cannot read {path}: {e}") from e
    if not isinstance(data, dict) or not data.get("server") or not data.get("key"):
        raise HookError(f"{path} needs both server and key")
    return data


def load_config() -> dict[str, str]:
    """Server and key, refusing a server the key must not be sent to (this
    also covers a config.json edited by hand or written by an older version)."""
    data = _read_config()
    server = str(data["server"]).rstrip("/")
    problem = server_url_problem(server, data.get("allow_insecure_http") is True)
    if problem is not None:
        raise InsecureServerError(problem)
    return {"server": server, "key": str(data["key"])}


def insecure_http_warning() -> str | None:
    """A warning when config.json relies on allow_insecure_http, else None."""
    try:
        data = _read_config()
    except HookError:
        return None
    server = str(data["server"]).rstrip("/")
    relied_on = server_url_problem(server) and not server_url_problem(server, True)
    if data.get("allow_insecure_http") is not True or not relied_on:
        return None
    return (
        f"Warning: allow_insecure_http is set, so the machine key goes to "
        f"{server} over plain http, where anyone on the network path can copy it."
    )


ProcessInfo = tuple[int, str, str]  # (parent pid, start time, exe name)

# Skipped in a chain: agents run hook commands through a shell (Git Bash on
# Windows, /bin/sh elsewhere), so a hook's parent is a short-lived shell that
# the adapter's chain never has.
SHELLS = frozenset(
    {"bash.exe", "sh.exe", "cmd.exe", "powershell.exe", "pwsh.exe"}
    | {"sh", "bash", "zsh", "dash"}
)
# Skipped at the bottom of a chain only: a Windows venv's Scripts\python.exe is
# a launcher that runs the real interpreter as its child.
LAUNCHERS = frozenset({"python.exe", "pythonw.exe"})
MAX_ANCESTORS = 64


class LookupFailed(Exception):
    """The process table could not be read (ps timed out or is missing), as
    opposed to the process being gone. The sweep must not delete on this."""


def _ps_lookup(pid: int) -> ProcessInfo | None:
    try:
        result = subprocess.run(
            ["ps", "-o", "ppid=,lstart=,comm=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            # Hooks and the adapter may run with different locales, and
            # lstart is locale-formatted; pin it so start times compare equal.
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise LookupFailed(pid) from e
    # No such process is exit 1 with nothing on stderr (macOS and procps);
    # anything else (killed, denied by a sandbox) says nothing about the pid.
    if result.returncode != 0 and (result.returncode != 1 or result.stderr):
        raise LookupFailed(pid)
    out = result.stdout.split()
    # lstart is five words in the C locale; comm is a path (login shells
    # start with "-") and may contain spaces.
    if len(out) < 7:
        return None
    name = os.path.basename(" ".join(out[6:])).lstrip("-")
    return int(out[0]), " ".join(out[1:6]), name


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    _k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
        ctypes.POINTER(wintypes.FILETIME)
    ] * 4
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _SNAPPROCESS = 0x2
    _QUERY_LIMITED = 0x1000
    _INVALID_HANDLE = wintypes.HANDLE(-1).value

    def _win_start(pid: int) -> str | None:
        handle = _k32.OpenProcess(_QUERY_LIMITED, False, pid)
        if not handle:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not _k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return None
            created = times[0]
            return str(created.dwHighDateTime << 32 | created.dwLowDateTime)
        finally:
            _k32.CloseHandle(handle)

    def _win_lookup(pid: int) -> ProcessInfo | None:
        snap = _k32.CreateToolhelp32Snapshot(_SNAPPROCESS, 0)
        if not snap or snap == _INVALID_HANDLE:
            raise LookupFailed(pid)
        try:
            entry = _ProcessEntry()
            entry.dwSize = ctypes.sizeof(_ProcessEntry)
            ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.th32ProcessID == pid:
                    start = _win_start(pid)
                    if start is None:  # alive, but its start time is unreadable
                        raise LookupFailed(pid)
                    return int(entry.th32ParentProcessID), start, entry.szExeFile
                ok = _k32.Process32NextW(snap, ctypes.byref(entry))
            return None
        finally:
            _k32.CloseHandle(snap)


def _lookup(pid: int) -> ProcessInfo | None:
    """The process, or None if it is gone. Raises LookupFailed."""
    if sys.platform == "win32":
        return _win_lookup(pid)
    return _ps_lookup(pid)


def _lookup_or_none(pid: int) -> ProcessInfo | None:
    try:
        return _lookup(pid)
    except LookupFailed:
        return None


def _process(pid: int) -> tuple[int, str] | None:
    """(parent pid, start time) for a live process, or None."""
    info = _lookup_or_none(pid)
    return None if info is None else (info[0], info[1])


def _walk(pid: int, lookup: Callable[[int], ProcessInfo | None]) -> list[Ancestor]:
    """(pid, start time) of every ancestor of `pid`, nearest first, without pid 1.

    Shells are left out, and so are Python launchers below the first kept
    ancestor. Stops at a pid loop (Windows reuses pids) or after MAX_ANCESTORS.
    """
    info = lookup(pid)
    chain: list[Ancestor] = []
    seen = {pid}
    current = info[0] if info else 0
    while current > 1 and current not in seen and len(seen) <= MAX_ANCESTORS:
        seen.add(current)
        parent = lookup(current)
        if parent is None:
            break
        name = parent[2].lower()
        if name not in SHELLS and (chain or name not in LAUNCHERS):
            chain.append((current, parent[1]))
        current = parent[0]
    return chain


def ancestors(pid: int | None = None) -> list[Ancestor]:
    """(pid, start time) of every ancestor of `pid`, nearest first, without pid 1."""
    return _walk(os.getpid() if pid is None else pid, _lookup_or_none)


SCRATCH_REPO = "scratch"
_TEMP_DIRS = (
    "/tmp",
    "/var/tmp",
    "/private/tmp",
    "/var/folders",
    "/private/var/folders",
)


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _temp_roots() -> list[str]:
    """The system temp folders, resolved: where eval and throwaway runs live."""
    found = [tempfile.gettempdir(), *_TEMP_DIRS]
    found += [os.environ[v] for v in ("TMPDIR", "TEMP", "TMP") if os.environ.get(v)]
    return [_norm(p) for p in found]


def _is_scratch(cwd: str) -> bool:
    """The home folder itself, or anywhere under a temp folder."""
    here = _norm(cwd)
    if here == _norm(str(Path.home())):
        return True
    return any(
        here == root or here.startswith(root.rstrip(os.sep) + os.sep)
        for root in map(_norm, _temp_roots())
    )


def _folder(cwd: str) -> tuple[str, bool]:
    """The folder a mailbox belongs to: the git worktree root, or the folder
    itself outside git. The bool says whether it is a git worktree."""
    try:
        top = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            # The adapter's stdin belongs to the MCP server. A child inheriting
            # it hangs at startup on Windows, past the timeout below.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
        )
        if top.returncode == 0 and top.stdout.strip():
            return top.stdout.strip(), True
    except (OSError, subprocess.SubprocessError):
        pass
    return cwd, False


MAX_BRANCH_CHARS = 100  # the server's limit; cut here so a long name never fails
_DETACHED = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _head_file(cwd: str) -> Path | None:
    """The HEAD file of the git checkout holding cwd: .git/HEAD, or for a
    worktree or submodule (.git is a file) the HEAD its gitdir line names."""
    folder = Path(cwd)
    for d in (folder, *folder.parents):
        dot_git = d / ".git"
        if dot_git.is_dir():
            return dot_git / "HEAD"
        if dot_git.is_file():
            line = dot_git.read_text(encoding="utf-8").strip()
            if not line.startswith("gitdir:"):
                return None
            return (d / line[len("gitdir:") :].strip()) / "HEAD"
    return None


def git_branch(cwd: str) -> str | None:
    """The git branch of cwd's checkout, read from HEAD without running git
    (hooks have 2 seconds, and git starts slowly on Windows). None outside
    git or on anything unexpected; never raises."""
    try:
        head_file = _head_file(cwd)
        if head_file is None:
            return None
        head = head_file.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    if head.startswith("ref:"):
        ref = head[len("ref:") :].strip()
        name = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
        if name.startswith("refs/"):
            name = name[len("refs/") :]
    elif _DETACHED.fullmatch(head):
        name = f"detached {head[:7]}"
    else:
        return None
    name = name.strip()[:MAX_BRANCH_CHARS]
    return name if name and name.isprintable() else None


def client_version() -> str | None:
    """This client's version. hook.py runs as a file, not as part of the
    package, so it asks the installed distribution."""
    try:
        return importlib.metadata.version("kampung-mcp")
    except Exception:
        return None


def _pins_path() -> Path:
    return cache_dir() / "mailboxes.json"


def _pins() -> dict[str, str]:
    """Folder -> mailbox name, as first registered. A damaged file counts as
    empty: hooks fail open."""
    try:
        data = json.loads(_pins_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)}


def _computed_name(folder: str, in_git: bool, cwd: str) -> str:
    if not in_git and _is_scratch(cwd):
        return SCRATCH_REPO
    name = os.path.basename(os.path.normpath(folder))
    cleaned = _NAME_BAD.sub("-", name)
    cleaned = re.sub(r"^[^A-Za-z0-9]+", "", cleaned)[:64]
    return cleaned or "root"


def repo_name(cwd: str) -> str:
    """The mailbox repo name. A folder keeps the name it first registered
    with (see pin_mailbox), so a later change to the rules below never moves
    it to another mailbox and strands its mail. Otherwise: the git worktree's
    directory name, made valid; outside git, the folder's own name, except
    the home folder and temp folders (eval and throwaway runs), which share
    the machine's one scratch mailbox so they do not each leave one behind."""
    return _mailbox(cwd)[1]


def _mailbox(cwd: str) -> tuple[str, str]:
    """The folder's pin key and its mailbox name, from one look at git."""
    folder, in_git = _folder(cwd)
    key = _norm(folder)
    pinned = _pins().get(key)
    return key, pinned if pinned is not None else _computed_name(folder, in_git, cwd)


def pin_mailbox(key: str, repo: str) -> None:
    """Record the folder's mailbox name after its first registration. Scratch
    is never pinned: home and temp folders are throwaway, and pinning each
    would grow the file without end. Written atomically; two hooks racing
    write the same value."""
    if repo == SCRATCH_REPO:
        return
    pins = _pins()
    if key in pins:
        return
    pins[key] = repo
    path = _pins_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(pins, indent=1, sort_keys=True))
    os.replace(tmp, path)


def _session_path(agent_session_id: str) -> Path:
    safe = _NAME_BAD.sub("_", agent_session_id)
    return sessions_dir() / f"{safe}.json"


T = TypeVar("T")

_LOCK_TRIES = 5
_LOCK_PAUSE = 0.04


def _past_locks(action: Callable[[], T]) -> T:
    """Run a file action, trying again for a moment on PermissionError: on
    Windows a virus scanner, the indexer or another hook's read can hold a
    file just written, and replacing or opening it fails until they let go."""
    for attempt in range(_LOCK_TRIES):
        try:
            return action()
        except PermissionError:
            if attempt == _LOCK_TRIES - 1:
                raise
            time.sleep(_LOCK_PAUSE)
    raise AssertionError("unreachable")


def write_session_file(agent_session_id: str, data: dict[str, object]) -> Path:
    path = _session_path(agent_session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data))
    _past_locks(lambda: os.replace(tmp, path))
    return path


def read_session_file(agent_session_id: str) -> dict[str, object] | None:
    path = _session_path(agent_session_id)
    try:
        data = json.loads(_past_locks(path.read_text))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def delete_session_file(agent_session_id: str) -> None:
    try:
        _session_path(agent_session_id).unlink()
    except FileNotFoundError:
        pass


# Idle wake (Claude Code): the adapter writes a fresh token into the session's
# wake file, Claude Code runs the FileChanged hook because SessionStart asked
# it to watch that file, and the hook answers through the ack file. The wake
# file existing is the one switch: only SessionStart with --idle-wake makes it.


def wake_dir() -> Path:
    return cache_dir() / "wake"


def _wake_name(agent_session_id: str) -> str:
    safe = _NAME_BAD.sub("_", agent_session_id)
    # "", "." and ".." would name the folder itself or its parent.
    return safe if safe.strip(".") else f"_{safe}"


def wake_path(agent_session_id: str) -> Path:
    return wake_dir() / _wake_name(agent_session_id)


def ack_path(agent_session_id: str) -> Path:
    return wake_dir() / f"{_wake_name(agent_session_id)}.ack"


def ensure_wake_file(agent_session_id: str) -> Path:
    """Create the session's wake file, empty, if it is missing. An existing
    file is left alone, content and times: a change would fire the watch."""
    path = wake_path(agent_session_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)  # a folder made by an older run or umask
    except OSError:
        pass
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    return path


def write_wake_token(agent_session_id: str) -> str | None:
    """Put a fresh random token in the session's wake file, which is what
    wakes it. Never creates the file: without one, idle wake is off."""
    path = wake_path(agent_session_id)
    if not path.is_file():
        return None
    token = secrets.token_hex(16)
    tmp = path.with_name(f".{path.name}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.replace(tmp, path)
    return token


def write_ack(agent_session_id: str) -> str:
    """Copy the wake file's token to the ack file, which tells the adapter
    that Claude Code ran the wake hook for that token. Returns the token."""
    token = read_token(wake_path(agent_session_id))
    path = ack_path(agent_session_id)
    tmp = path.with_name(f".{path.name}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    try:
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return token


def read_token(path: Path) -> str:
    try:
        return path.read_text().strip()
    except (OSError, ValueError):
        return ""


def delete_wake_files(agent_session_id: str) -> None:
    for path in (wake_path(agent_session_id), ack_path(agent_session_id)):
        try:
            path.unlink()
        except OSError:
            pass


def idle_wake_on(agent: str, agent_session_id: object) -> bool:
    """Whether this session can be woken through its wake file."""
    return (
        agent == "claude-code"
        and isinstance(agent_session_id, str)
        and wake_path(agent_session_id).is_file()
    )


def list_session_files() -> list[dict[str, object]]:
    files = []
    for path in sorted(sessions_dir().glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            files.append(data)
    return files


def sweep_stale_files() -> int:
    """Delete session files whose nearest recorded ancestor is no longer alive,
    with their wake files, and wake files left without a session file.
    Returns the session files removed."""
    removed = 0
    now = time.time()
    for path in sessions_dir().glob("*.json"):
        try:
            data = json.loads(path.read_text())
            if data.get("agent") == "codex":
                if now - float(data.get("written_at", now)) > SESSION_FILE_MAX_AGE:
                    path.unlink(missing_ok=True)
                    removed += 1
                continue
            pid, start = data["ancestors"][0]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
        try:
            live = _lookup(int(pid))
        except LookupFailed:
            continue  # unknown is not dead: keep the file
        if live is None or live[1] != start:
            path.unlink(missing_ok=True)
            delete_wake_files(path.stem)
            removed += 1
    _sweep_orphan_wake_files(now)
    _sweep_codex_jobs(now)
    return removed


def _sweep_orphan_wake_files(now: float) -> None:
    try:
        paths = list(wake_dir().iterdir())
    except OSError:
        return  # no wake folder: idle wake was never on
    for path in paths:
        name = path.name.removesuffix(".ack")
        try:
            if (sessions_dir() / f"{name}.json").exists():
                continue
            if now - path.stat().st_mtime > WAKE_ORPHAN_AGE:
                path.unlink()
        except OSError:
            continue


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand a redirect back as an HTTPError: urllib would re-send the
    Authorization header wherever it points, plain http included."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def open_url(request: urllib.request.Request, timeout: float) -> Any:
    """urlopen, without following redirects."""
    return _OPENER.open(request, timeout=timeout)


def api(
    method: str,
    path: str,
    body: dict[str, object] | None = None,
    timeout: float = 2.0,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object]]:
    """Call the Kampung server. 4xx comes back as (status, body); 5xx and
    network failures raise HookError."""
    config = load_config()
    request = urllib.request.Request(
        config["server"] + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {config['key']}",
            "Content-Type": "application/json",
            **(headers or {}),
        },
    )
    try:
        with open_url(request, timeout) as response:
            return response.status, _json(response.read())
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            raise HttpStatusError(f"{method} {path}: HTTP {e.code}", e.code) from e
        return e.code, _json(e.read())
    except (
        urllib.error.URLError,
        OSError,
        TimeoutError,
        http.client.HTTPException,
    ) as e:
        # HTTPException: a reply cut short or garbled on a flaky link.
        raise HookError(f"{method} {path}: {e}") from e


def _json(raw: bytes) -> dict[str, object]:
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def in_background(agent: str, agent_session_id: object = None) -> bool:
    """Whether nobody watches this session: a Codex job (see is_codex_job),
    or a Claude Code background session (claude --bg,
    /background, a background agent). Claude Code sets CLAUDE_JOB_DIR only
    there; such a session cannot get Channels push. Only Claude Code counts:
    a codex started from that session's shell inherits the variable."""
    if agent == "codex":
        return isinstance(agent_session_id, str) and codex_job(agent_session_id)
    return agent == "claude-code" and bool(os.environ.get("CLAUDE_JOB_DIR"))


def register(
    agent: str,
    cwd: str,
    hooks: bool,
    agent_session_id: str | None = None,
    timeout: float = 2.0,
    ancestry: bool = True,
    report_branch: bool = True,
    title: Title | None = None,
) -> dict[str, object]:
    """Register (or revive) a session and return its session-file contents.

    Without `report_branch` the branch is left as the server has it: the
    adapter cannot tell a session's folder (every Codex window shares one
    daemon), so only the hooks report it.

    Without `ancestry` the file records no ancestors: Codex files are adopted
    by session id, and every Codex process shares one long-lived daemon.
    """
    key, repo = _mailbox(cwd)
    body: dict[str, object] = {
        "agent": agent,
        "cwd": cwd,
        "repo": repo,
        "hooks": hooks,
    }
    if agent_session_id is not None:
        body["agent_session_id"] = agent_session_id
    background = in_background(agent, agent_session_id)
    if background:
        # Sent only when set: a server before 0.4 ignores it either way.
        body["background"] = True
    if idle_wake_on(agent, agent_session_id):
        body["idle_wake"] = True  # likewise: a server before 0.5 ignores it
    # A server before 0.6 ignores both.
    branch = git_branch(cwd) or ""
    if report_branch:
        body["branch"] = branch
    version = client_version()
    if version is not None:
        body["client_version"] = version
    if title is not None:  # a server before 0.11 ignores both
        body["title_kind"], body["title"] = title
    status, data = api("POST", "/v1/sessions", body, timeout)
    if status != 200:
        raise HookError(f"register failed: HTTP {status} {data.get('error')}")
    try:
        pin_mailbox(key, repo)
    except OSError:
        pass  # a later registration pins it; never fail a hook over this
    return {
        "session": str(data["session"]),
        "suffix": data["suffix"],
        "mailbox": data["mailbox"],
        "cwd": cwd,
        "written_at": time.time(),
        "hooks": hooks,
        "agent": agent,
        "agent_session_id": agent_session_id,
        "ancestors": [list(a) for a in ancestors()] if ancestry else [],
        "background": background,
        # Only a server that keeps the branch echoes it; with an older one the
        # branch counts as unsent, so it goes again once the server is new.
        **({"branch_sent": branch} if report_branch and "branch" in data else {}),
        **({"title_sent": list(title)} if title and "name" in data else {}),
    }


# Hook events --------------------------------------------------------------

Event = dict[str, Any]


class _Clock:
    """Per-run deadline, so retries never push a hook past Claude Code's limit."""

    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds

    def timeout(self) -> float:
        left = self._end - time.monotonic()
        if left <= 0:
            raise HookError("hook deadline passed")
        return min(HTTP_TIMEOUT, left)


def _agent(event: Event) -> str:
    """The agent this hook runs for: `main` stores its --agent argument here."""
    return str(event.get("_kampung_agent", "claude-code"))


Title = tuple[str, str]  # (kind, text): kind is "env", "rename" or "auto"


def _clean_title(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())[:MAX_TITLE_CHARS]
    return text or None


def _tail_lines(path: Path, size: int) -> list[bytes]:
    """The whole lines in the last `size` bytes of a file."""
    with path.open("rb") as f:
        end = f.seek(0, os.SEEK_END)
        start = max(0, end - size)
        f.seek(start)
        lines = f.read(size).split(b"\n")
    return lines[1:] if start > 0 else lines  # the first may be cut


def _json_line(line: bytes) -> dict[str, object] | None:
    try:
        obj = json.loads(line)
    except ValueError:  # includes a bad encoding
        return None
    return obj if isinstance(obj, dict) else None


def claude_title(path: object) -> Title | None:
    """Claude Code's title for the session: a /rename one ("custom-title")
    wins over the automatic one ("ai-title"), newest first."""
    if not isinstance(path, str) or not path:
        return None
    try:
        lines = _tail_lines(Path(path), TRANSCRIPT_TAIL)
    except OSError:
        return None
    auto = None
    for line in reversed(lines):
        if b'"custom-title"' in line:
            obj = _json_line(line)
            if obj and obj.get("type") == "custom-title":
                title = _clean_title(obj.get("customTitle"))
                if title:
                    return ("rename", title)
        elif auto is None and b'"ai-title"' in line:
            obj = _json_line(line)
            if obj and obj.get("type") == "ai-title":
                auto = _clean_title(obj.get("aiTitle"))
    return ("auto", auto) if auto else None


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_title(thread_id: str) -> Title | None:
    """Codex's name for the thread, from the newest line for it in its
    session index. Codex does not say whether a person chose it."""
    try:
        lines = _tail_lines(codex_home() / "session_index.jsonl", CODEX_INDEX_TAIL)
    except OSError:
        return None
    needle = json.dumps(thread_id).encode()
    for line in reversed(lines):
        if needle not in line:
            continue
        obj = _json_line(line)
        if obj and obj.get("id") == thread_id:
            title = _clean_title(obj.get("thread_name"))
            return ("auto", title) if title else None
    return None


def env_title() -> Title | None:
    title = _clean_title(os.environ.get("KAMPUNG_NAME"))
    return ("env", title) if title else None


def session_title(event: Event) -> Title | None:
    """The session's title, strongest first, or None. Never raises: a name is
    cosmetic, and must not cost a hook its wake check."""
    try:
        sid = event.get("session_id")
        if _agent(event) == "codex":
            # Every Codex window runs under one shared daemon, so its
            # environment cannot name one window: KAMPUNG_NAME is ignored.
            return codex_title(sid) if isinstance(sid, str) else None
        title = env_title()
        if title:
            return title
        return claude_title(event.get("transcript_path"))
    except Exception:  # noqa: BLE001 - fail open on anything unexpected
        return None


# Like the step, the title rides in a header, never the URL.
TITLE_HEADER = "X-Kampung-Title"
TITLE_KIND_HEADER = "X-Kampung-Title-Kind"


def _title_headers(
    data: dict[str, object] | None, title: Title | None
) -> dict[str, str]:
    """The title to send with a peek: only one not yet sent."""
    if data is None or title is None or data.get("title_sent") == list(title):
        return {}
    return {
        TITLE_HEADER: urllib.parse.quote(title[1], safe=""),
        TITLE_KIND_HEADER: title[0],
    }


def _mark_title_sent(sid: str, body: dict[str, object], title: Title | None) -> None:
    data = read_session_file(sid)
    if title is None or "title" not in body or data is None:
        return  # an older server does not echo it, so it counts as unsent
    if data.get("title_sent") == list(title):
        return
    try:
        write_session_file(sid, {**data, "title_sent": list(title)})
    except OSError:
        pass  # sent again next time


def _register_and_save(event: Event, clock: _Clock) -> dict[str, object]:
    sid = str(event["session_id"])
    agent = _agent(event)
    data = register(
        agent,
        str(event["cwd"]),
        True,
        sid,
        clock.timeout(),
        agent != "codex",
        title=session_title(event),
    )
    write_session_file(sid, data)
    return data


def _session(event: Event) -> dict[str, object]:
    data = read_session_file(str(event["session_id"]))
    if data is None:
        raise HookError("no session file for this session")
    return data


def _call(
    event: Event,
    clock: _Clock,
    method: str,
    action: str,
    revive: bool,
    body: dict[str, object] | None = None,
    query: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, object]:
    """Call /v1/sessions/{id}/{action}; on 409 or 404 re-register and retry once.

    409: the session ended, and re-registering revives it. 404: the server
    deleted it long after it ended (or the database was restored), and
    re-registering gives the window a fresh one."""
    data = (
        _session(event)
        if not revive
        else (
            read_session_file(str(event["session_id"]))
            or _register_and_save(event, clock)
        )
    )
    for attempt in range(2):
        path = f"/v1/sessions/{data['session']}/{action}"
        if query:
            path += "?" + urllib.parse.urlencode(query)
        status, answer = api(method, path, body, clock.timeout(), headers)
        if status == 200:
            return answer
        if status in (404, 409) and attempt == 0:
            data = _register_and_save(event, clock)
            continue
        raise HookError(f"{action}: HTTP {status} {answer.get('error')}")
    raise HookError(f"{action}: gave up")


def watch_output(event: Event, name: str) -> dict[str, object] | None:
    """What a hook prints to make Claude Code watch this session's wake file,
    or None when the session has none."""
    sid = event.get("session_id")
    if not isinstance(sid, str) or not idle_wake_on(_agent(event), sid):
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": name,
            "watchPaths": [str(wake_path(sid))],
        }
    }


def on_session_start(event: Event, clock: _Clock) -> dict[str, object] | None:
    sweep_stale_files()  # first: it may remove this session's files from a dead run
    watch = None
    if _agent(event) != "codex" and event.get("_kampung_idle_wake"):
        ensure_wake_file(str(event["session_id"]))
        watch = watch_output(event, "SessionStart")
        # The watch does not depend on the server: main prints it even when
        # the register call below fails or outlives the deadline.
        event["_kampung_output"] = watch
    _register_and_save(event, clock)
    if _agent(event) != "codex":
        return watch
    # The Codex adapter learns its session only from a tool call; this one
    # binds it early, so idle wake works, and reads anything already waiting.
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": CODEX_START_CONTEXT,
        }
    }


# A Codex thread another program runs as a job is not a window someone uses.
# OpenAI's Codex plugin for Claude Code names itself as the thread's
# originator; its review threads have no transcript. The originator alone is
# not enough: it stays when a person opens such a thread with `codex resume`
# (or a fork of it). Only the plugin's own processes have its variable.
# `codex exec` names itself too, and starts its own thread; anyone who opens
# that thread later resumes it.
JOB_ORIGINATOR = "Claude Code"
JOB_ENV = "CODEX_COMPANION_SESSION_ID"
EXEC_ORIGINATOR = "codex_exec"
MARKER_TRIES = 5
JOB_META_BYTES = 1024 * 1024  # the first line holds the base instructions too


def is_codex_job(event: Event) -> bool:
    """Whether this Codex thread is a job, not a window. When unsure (no
    transcript_path, a file that is missing or reads oddly), it is a window."""
    if _agent(event) != "codex" or "transcript_path" not in event:
        return False
    path = event["transcript_path"]
    if path is None:
        return True
    try:
        with open(str(path), "rb") as f:
            meta = json.loads(f.readline(JOB_META_BYTES))
        originator = meta["payload"]["originator"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if originator == JOB_ORIGINATOR:
        return bool(os.environ.get(JOB_ENV))
    if originator == EXEC_ORIGINATOR:
        source = event.get("source")
        if event.get("hook_event_name") == "SessionStart" and source != "compact":
            return source == "startup"
        # As its start said. A long run fires SessionStart again, mid-turn, each
        # time Codex compacts it.
        return codex_job(str(event.get("session_id")))
    return False


def codex_jobs_dir() -> Path:
    return cache_dir() / "codex-jobs"


def _job_path(sid: str) -> Path:
    return codex_jobs_dir() / _wake_name(sid)


def mark_codex_job(sid: str) -> None:
    """Tell the adapter, which sees only the thread's id, that it is a job."""
    path = _job_path(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def unmark_codex_job(event: Event) -> None:
    """A person has opened what was a job's thread: it is a window now."""
    path = _job_path(str(event.get("session_id")))
    for _ in range(MARKER_TRIES):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError:  # Windows, while another program has the file open
            time.sleep(0.05)
    # Still there: never fail a window's hook over this.


def codex_job(sid: str) -> bool:
    return _job_path(sid).is_file()


def _sweep_codex_jobs(now: float) -> None:
    try:
        for path in codex_jobs_dir().iterdir():
            if now - path.stat().st_mtime > SESSION_FILE_MAX_AGE:
                path.unlink(missing_ok=True)
    except OSError:
        return  # no folder: no job ran here


def _turn_path(sid: str) -> Path:
    return cache_dir() / "turn" / _NAME_BAD.sub("_", sid)


def mark_turn(sid: str) -> None:
    """Mark a Codex session as mid-turn, for the waker (see turn_active)."""
    path = _turn_path(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def end_turn(sid: str) -> None:
    _turn_path(sid).unlink(missing_ok=True)


def turn_active(sid: str) -> bool:
    """True while a Codex turn runs. The waker skips `codex queue` then:
    Codex would run the queued prompt after the turn, when the nudge or the
    Stop hook has already had the mail read."""
    try:
        return time.time() - _turn_path(sid).stat().st_mtime < TURN_STALE
    except OSError:
        return False


def _current_branch(event: Event) -> tuple[dict[str, object] | None, str]:
    """The session file and the branch of the session's registered folder
    (the event's cwd only when there is no file yet): the same folder as the
    cwd and mailbox peers see, never where the session has cd'd since."""
    data = read_session_file(str(event["session_id"]))
    cwd = data.get("cwd") if data else None
    if not isinstance(cwd, str) or not cwd:
        cwd = event.get("cwd")
    branch = git_branch(cwd) if isinstance(cwd, str) and cwd else None
    return data, branch or ""


def _mark_branch_sent(sid: str, branch: str) -> None:
    data = read_session_file(sid)
    if data is None or data.get("branch_sent") == branch:
        return
    try:
        write_session_file(sid, {**data, "branch_sent": branch})
    except OSError:
        pass  # sent again next time; never fail a hook over this


def step_from_tool(event: Event) -> str | None:
    """The session's latest step, from a PostToolUse event: the description the
    agent gave a command or a subagent, or the file it read or edited. None for
    anything else (Kampung's own tools, searches, a bare command)."""
    tool = str(event.get("tool_name", ""))
    raw = event.get("tool_input")
    given = raw if isinstance(raw, dict) else {}
    if tool.startswith("mcp__"):
        return None
    step: str | None = None
    description = given.get("description")
    if isinstance(description, str) and description.strip():
        step = description
    elif isinstance(given.get("file_path"), str) and given["file_path"]:
        name = os.path.basename(str(given["file_path"]))
        step = f"reading {name}" if tool == "Read" else f"editing {name}"
    elif tool == "apply_patch" or "patch" in tool.lower():
        text = raw if isinstance(raw, str) else str(given.get("input", ""))
        found = _PATCH_FILE.search(text)
        if found:
            step = f"editing {os.path.basename(found.group(1).strip())}"
    elif isinstance(given.get("command"), str):
        programs = programs_in(str(given["command"]))
        if programs:
            step = "running " + ", ".join(programs)
    if step is None:
        return None
    return _one_line(step)


def _one_line(text: str) -> str | None:
    """One line of printable characters, at most MAX_NOW_CHARS; None if empty."""
    text = " ".join(text.split())  # one line, no control characters
    text = "".join(c for c in text if c.isprintable())
    return text[:MAX_NOW_CHARS].strip() or None


def tool_label(tool: str) -> str | None:
    """A tool's name for a permission dialog nothing else describes: "using
    kampung inbox" for an MCP tool, "using WebFetch" for another. Never its
    arguments. None when there is no usable name."""
    if tool.startswith("mcp__"):
        server, _, name = tool[len("mcp__") :].partition("__")
        if not server:
            return None
        tool = f"{server} {name}" if name else server
    if _one_line(tool) is None:
        return None
    return _one_line(f"using {tool}")


_WRAPPERS = frozenset({"sudo", "env", "time", "nohup", "exec", "command", "xargs"})
_BUILTINS = frozenset(
    {
        "cd", "echo", "export", "source", "set", "unset", "test", "read",
        "pwd", "exit", "alias", "type", "printf", "eval", "trap", "wait",
        "kill", "true", "false", "pushd", "popd", "ulimit", "umask", "shift",
    }
)  # fmt: skip
# PowerShell cmdlets are not on PATH: only these common ones count, by name.
_CMDLETS = frozenset(
    {
        "Get-ChildItem", "Get-Content", "Set-Content", "Add-Content",
        "Get-Item", "New-Item", "Remove-Item", "Copy-Item", "Move-Item",
        "Rename-Item", "Test-Path", "Get-Location", "Set-Location",
        "Select-String", "Select-Object", "Where-Object", "ForEach-Object",
        "Sort-Object", "Measure-Object", "Format-Table", "Format-List",
        "Out-File", "Out-Null", "Write-Host", "Write-Output", "Get-Process",
        "Stop-Process", "Start-Process", "Get-Service", "Restart-Service",
        "Invoke-WebRequest", "Invoke-RestMethod", "Expand-Archive",
        "Compress-Archive", "Get-Date", "Start-Sleep", "Get-Command",
        "Resolve-Path", "Join-Path", "Split-Path", "ConvertTo-Json",
        "ConvertFrom-Json", "Get-ScheduledTask", "Start-ScheduledTask",
    }
)  # fmt: skip
_CMDLET_NAMES = {name.lower(): name for name in _CMDLETS}  # case-blind
_MAX_LOOKUPS = 10  # PATH searches per command, so a long command stays fast
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SEPARATORS = "();<>|&\n"
_PROGRAM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,39}")


def is_program(name: str) -> bool:
    """Whether a word names a program here: a shell builtin, a PowerShell
    cmdlet, or something on PATH. A secret, a value or a folder name is none
    of these, so it can never become a step."""
    if name in _BUILTINS or name in _CMDLETS:
        return True
    return shutil.which(name) is not None


def programs_in(command: str, most: int = 3) -> list[str]:
    """The programs a shell command runs, by bare name, in order and without
    repeats: never an argument, a value or a path, since those can carry a
    secret or a private folder name.

    The command is split by shell rules to find each command's first word,
    and a word counts only if it names a program on this machine
    (`is_program`); anything else, such as a value the splitter mistook for a
    command, is skipped. A command that cannot be split reports nothing."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_SEPARATORS)
    lexer.whitespace = " \t\r"  # a newline separates commands, like ;
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return []
    found: list[str] = []
    expect_program, skip_next, lookups = True, False, 0
    for word in words:
        if word and set(word) <= set(_SEPARATORS):
            if set(word) & set("<>"):
                skip_next = True  # a redirection's target is a file name
            elif set(word) != {")"}:  # after `)`, the outer command's arguments
                expect_program = True
            continue
        if skip_next:
            skip_next = False
            continue
        if not expect_program:
            continue
        if _ASSIGNMENT.match(word) or word in _WRAPPERS or word.startswith("-"):
            continue
        expect_program = False  # only a command's first word can name it
        if word.startswith("$") or lookups >= _MAX_LOOKUPS:
            continue  # a variable, or enough searching for one command
        name = re.split(r"[\\/]", word.strip("`'\"{}"))[-1]
        name = _CMDLET_NAMES.get(name.lower(), name)  # PowerShell ignores case
        lookups += 1
        if not (_PROGRAM.fullmatch(name) and is_program(name)):
            continue
        if name not in found:
            found.append(name)
            if len(found) >= most:
                break
    return found


def _record_step(event: Event) -> None:
    """Keep the latest step in the session file; the next peek sends it."""
    step = step_from_tool(event)
    if step is None:
        return
    sid = str(event["session_id"])
    data = read_session_file(sid)
    if data is None or data.get("now") == step:
        return
    try:
        write_session_file(sid, {**data, "now": step})
    except OSError:
        pass  # a missed step; never fail a hook over this


# The step rides in a header, never the URL: a URL reaches access logs and
# error messages before the server's secret check can drop the step.
STEP_HEADER = "X-Kampung-Now"


def _step_header(data: dict[str, object] | None) -> dict[str, str]:
    """The step to send with a peek: only one not yet sent, percent-encoded
    so any text fits in a header."""
    if data is None:
        return {}
    step = data.get("now")
    if isinstance(step, str) and step and data.get("now_sent") != step:
        return {STEP_HEADER: urllib.parse.quote(step, safe="")}
    return {}


def _mark_step_sent(sid: str, body: dict[str, object]) -> None:
    sent = body.get("now")
    data = read_session_file(sid)
    if not isinstance(sent, str) or data is None or data.get("now_sent") == sent:
        return
    try:
        write_session_file(sid, {**data, "now_sent": sent})
    except OSError:
        pass  # sent again next time


def _clear_waiting(event: Event, clock: _Clock) -> None:
    sid = str(event["session_id"])
    if close_dialogs(sid, main_only=True):
        sync_waiting(sid, clock)


def _close_finished(event: Event) -> bool:
    """Remove the dialog of the tool call that finished. Local only: the
    caller tells the server afterwards. True if a file went."""
    sid = str(event["session_id"])
    if not waiting_dir(sid).is_dir():
        return False
    key = dialog_key(str(event.get("tool_name", "")), event.get("tool_input"))
    return close_dialogs(sid, dialog_name(key, _agent_id(event)))


def on_user_prompt(event: Event, clock: _Clock) -> dict[str, object] | None:
    if _agent(event) == "codex":
        mark_turn(str(event["session_id"]))
    # A turn started by a Channels push also fires UserPromptSubmit, with the
    # notification as the prompt. That is not the user typing, so it must not
    # reset the loop guard.
    # A `codex queue` wake is the same case for Codex, and so is a turn
    # Claude Code starts by itself (a file wake, a background task notice).
    prompt = str(event.get("prompt", "")).lstrip()
    if prompt.startswith((CHANNEL_PREFIX, WAKE_PREFIX, TASK_PREFIX)):
        _waiting_step("UserPromptSubmit", lambda: _clear_waiting(event, clock))
        return None
    # Registers when the session file is missing (SessionStart failed earlier):
    # a deliberate departure from fail-open, so the window recovers.
    _, branch = _current_branch(event)
    answer = _call(
        event, clock, "POST", "human-turn", revive=True, body={"branch": branch}
    )
    if "branch" in answer:  # a server before 0.6 does not keep it
        _mark_branch_sent(str(event["session_id"]), branch)
    # The server's human-turn cleared the waiting state, so only the local
    # files go. A background subagent's dialog outlives the turn: it stays,
    # and the server is told about it again.
    sid = str(event["session_id"])
    close_dialogs(sid, main_only=True)
    if open_dialogs(sid):

        def repost() -> None:
            # Unlinking works on a full disk, where writing the marker fails.
            _record_posted(sid, None)
            sync_waiting(sid, clock)

        _waiting_step("UserPromptSubmit", repost)
    else:
        shutil.rmtree(waiting_dir(sid), ignore_errors=True)
    return None


# Open permission dialogs (Claude Code). PermissionRequest fires when a dialog
# opens and has no close event, so each one is a file under waiting/<session>/
# named by a hash of the tool call. PostToolUse of that call, Stop, a new
# prompt or SessionEnd removes it. The text sent to the server is a step
# description (never a command's arguments), so it carries no secret.

WAITING_FALLBACK = "a tool call"
POSTED = ".posted"  # what the server was last told, in the same folder


def waiting_dir(agent_session_id: str) -> Path:
    return cache_dir() / "waiting" / _wake_name(agent_session_id)


def dialog_key(tool_name: str, tool_input: object) -> str:
    raw = json.dumps([tool_name, tool_input], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def dialog_name(key: str, agent_id: object) -> str:
    """A dialog's file name without .json. Two agents can ask for the same
    call, so a subagent's carries its agent id."""
    if isinstance(agent_id, str) and agent_id:
        return f"{key}-{_wake_name(agent_id)}"
    return key


def open_dialog(sid: str, event: Event) -> None:
    tool = str(event.get("tool_name", ""))
    key = dialog_key(tool, event.get("tool_input"))
    folder = waiting_dir(sid)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = {
        "text": step_from_tool(event) or tool_label(tool) or WAITING_FALLBACK,
        "tool_name": tool,
        "key": key,
        "agent_id": _agent_id(event),
        "transcript_path": _dialog_transcript(event),
        "opened_at": time.time(),
    }
    temp = folder / f"{key}.{secrets.token_hex(4)}.tmp"
    temp.write_text(json.dumps(data))
    os.replace(temp, folder / f"{dialog_name(key, data['agent_id'])}.json")


def _agent_id(event: Event) -> str | None:
    agent_id = event.get("agent_id")
    return agent_id if isinstance(agent_id, str) and agent_id else None


def _dialog_transcript(event: Event) -> object:
    """The transcript that shows the dialog's tool call: a subagent's lives
    in <main transcript without .jsonl>/subagents/agent-<agent_id>.jsonl."""
    path = event.get("transcript_path")
    agent_id = event.get("agent_id")
    if isinstance(path, str) and path and isinstance(agent_id, str) and agent_id:
        base = path.removesuffix(".jsonl")
        return str(Path(base) / "subagents" / f"agent-{agent_id}.jsonl")
    return path


def close_dialogs(sid: str, name: str | None = None, main_only: bool = False) -> bool:
    """Remove one dialog (by dialog_name) or all of them. With main_only, keep the
    subagents' dialogs: a file without agent_id (written before the field
    existed) counts as the main agent's. True if any file went."""
    folder = waiting_dir(sid)
    removed = False
    try:
        names = [f"{name}.json"] if name is not None else os.listdir(folder)
    except OSError:
        return False
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            if main_only and _is_subagent(folder / name):
                continue
            (folder / name).unlink()
            removed = True
        except OSError:
            pass
    return removed


def _is_subagent(path: Path) -> bool:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and isinstance(data.get("agent_id"), str)


def open_dialogs(sid: str) -> list[dict[str, object]]:
    """The open dialogs, the newest last. Unreadable files are skipped."""
    found: list[dict[str, object]] = []
    try:
        names = sorted(os.listdir(waiting_dir(sid)))
    except OSError:
        return found
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            data = json.loads((waiting_dir(sid) / name).read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("text"), str):
            found.append(data)

    def opened(item: dict[str, object]) -> float:
        value = item.get("opened_at")
        return float(value) if isinstance(value, (int, float)) else 0.0

    found.sort(key=opened)
    return found


def _newest_text(sid: str) -> str | None:
    dialogs = open_dialogs(sid)
    return str(dialogs[-1]["text"]) if dialogs else None


_UNKNOWN = object()  # a .posted file that cannot be read


def _posted(sid: str) -> object:
    """What the server was last told (a text or None), _UNKNOWN when the
    record cannot be read. No record means nothing is set there."""
    try:
        data = json.loads((waiting_dir(sid) / POSTED).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return _UNKNOWN
    what = data.get("what", _UNKNOWN) if isinstance(data, dict) else _UNKNOWN
    return what if what is None or isinstance(what, str) else _UNKNOWN


def _record_posted(sid: str, text: str | None) -> None:
    if text is None:
        (waiting_dir(sid) / POSTED).unlink(missing_ok=True)
        return
    _write_posted(sid, {"what": text})


def _write_posted(sid: str, record: dict[str, str]) -> None:
    folder = waiting_dir(sid)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = folder / f"{POSTED}.{secrets.token_hex(4)}.tmp"
    temp.write_text(json.dumps(record))
    os.replace(temp, folder / POSTED)


def sync_waiting(sid: str, clock: _Clock) -> None:
    """Tell the server what the session waits for: the newest open dialog's
    text, or null, and record it in .posted after a 200. Posts again once if
    a dialog opened meanwhile. Never registers: a refused post (404, 429) is
    logged and left for the adapter's reconcile."""
    data = read_session_file(sid)
    if data is None:
        return
    path = f"/v1/sessions/{data['session']}/waiting"
    text = _newest_text(sid)
    for _ in range(2):
        # Until a 200 says otherwise the server's state is unknown: it may
        # save a post whose answer is lost. An unknown record is retried.
        _write_posted(sid, {})
        status, _ = api("POST", path, {"what": text}, clock.timeout())
        if status != 200:
            _log("waiting", HookError(f"POST {path}: HTTP {status}"))
            return
        _record_posted(sid, text)
        latest = _newest_text(sid)
        if latest == text:
            return
        text = latest


RECONCILE_INTERVAL = 10.0  # seconds between the adapter's reconcile runs
DIALOG_NOT_FOUND_AFTER = 120.0  # a dialog the transcript never shows goes


def dialog_closed(transcript: Path, tool_name: str, key: str) -> bool | None:
    """Whether the tool call behind a dialog got a result: True closed, False
    open, None when its tool_use is not in the transcript tail or the file
    cannot be read."""
    try:
        lines = _tail_lines(transcript, DIALOG_TAIL)
    except OSError:
        return None
    target: str | None = None
    closed = False
    for line in lines:
        obj = _json_line(line)
        message = obj.get("message") if obj else None
        content = message.get("content") if isinstance(message, dict) else None
        if not obj or not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if obj.get("type") == "assistant" and block.get("type") == "tool_use":
                block_id = block.get("id")
                if (
                    isinstance(block_id, str)
                    and block.get("name") == tool_name
                    and dialog_key(tool_name, block.get("input")) == key
                ):
                    target, closed = block_id, False
            elif obj.get("type") == "user" and block.get("type") == "tool_result":
                if target is not None and block.get("tool_use_id") == target:
                    closed = True
    return None if target is None else closed


def reconcile_waiting(sid: str, now: float) -> bool:
    """Remove the dialog files whose tool call got a result (a denial fires no
    hook) or that the transcript never showed within two minutes, then tell
    the server when a file went or the server was not told the newest text
    (a post that failed earlier). True when a file went."""
    removed = False
    for dialog in open_dialogs(sid):
        key, tool = dialog.get("key"), dialog.get("tool_name")
        path = dialog.get("transcript_path")
        if not isinstance(key, str) or not isinstance(tool, str):
            continue
        state = None
        if isinstance(path, str) and path:
            state = dialog_closed(Path(path), tool, key)
        opened = dialog.get("opened_at")
        age = now - opened if isinstance(opened, (int, float)) else 0.0
        if state is True or (state is None and age > DIALOG_NOT_FOUND_AFTER):
            name = dialog_name(key, dialog.get("agent_id"))
            removed = close_dialogs(sid, name) or removed
    if removed or _posted(sid) != _newest_text(sid):
        sync_waiting(sid, _Clock(HTTP_TIMEOUT))
    return removed


def _waiting_step(name: str, step: Callable[[], object]) -> None:
    try:
        step()
    except Exception as e:  # noqa: BLE001 - a hook never fails over this
        _log(name, e)


def on_permission_request(event: Event, clock: _Clock) -> None:
    if _agent(event) == "codex":
        return None
    sid = str(event["session_id"])
    open_dialog(sid, event)
    sync_waiting(sid, clock)
    return None


Seen = str | int | None  # what was last announced: a message id, or a count


def new_mail(body: dict[str, object], seen: Seen) -> tuple[bool, Seen]:
    """Whether a peek shows wakeable mail not announced yet, and what to
    remember as announced. A server that sends `newest` (the newest wakeable
    message id) catches one message replacing another between peeks, which
    leaves the count unchanged; older servers send only the count."""
    wakeable = int(str(body.get("wakeable", 0)))
    newest = body.get("newest")
    if isinstance(newest, str):
        return wakeable > 0 and newest != seen, newest
    count = seen if isinstance(seen, int) else 0
    return wakeable > count, wakeable


class NudgeState(TypedDict):
    checked: float
    notified: Seen


def _nudge_path(event: Event) -> Path:
    return (
        cache_dir() / "nudge" / f"{_NAME_BAD.sub('_', str(event['session_id']))}.json"
    )


def _nudge_state(path: Path) -> NudgeState:
    try:
        data = json.loads(path.read_text())
        checked = float(data["checked"])
        notified = data.get("notified")
    except (OSError, ValueError, KeyError, TypeError):
        return {"checked": 0.0, "notified": None}
    if not math.isfinite(checked):
        checked = 0.0  # json.loads accepts NaN and Infinity
    if isinstance(notified, float) and notified.is_integer():
        notified = int(notified)  # a count written by an older client
    if not isinstance(notified, (str, int)) or isinstance(notified, bool):
        notified = None
    return {"checked": checked, "notified": notified}


def _save_nudge_state(path: Path, state: NudgeState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


def on_post_tool_use(event: Event, clock: _Clock) -> dict[str, object] | None:
    """Mid-turn nudge: tell a busy agent about new wakeable mail, at most once
    per new message and at most one server check every NUDGE_INTERVAL."""
    if _agent(event) == "codex":
        mark_turn(str(event["session_id"]))  # keeps a long turn from going stale
    _record_step(event)
    closed: list[bool] = []
    _waiting_step("PostToolUse", lambda: closed.append(_close_finished(event)))
    result: dict[str, object] | None = None
    try:
        result = _nudge(event, clock)
        return result
    finally:
        if result is not None:
            # Printed by main() if the waiting post below runs past the deadline.
            event["_kampung_output"] = result
        # After the nudge, so a slow waiting post never eats the peek's time.
        if any(closed):
            sid = str(event["session_id"])
            _waiting_step("PostToolUse", lambda: sync_waiting(sid, clock))


def _nudge(event: Event, clock: _Clock) -> dict[str, object] | None:
    path = _nudge_path(event)
    if str(event.get("tool_name", "")).startswith("mcp__kampung__"):
        # The agent is already talking to Kampung; whatever it read is handled.
        _save_nudge_state(path, {"checked": time.time(), "notified": None})
        return None
    state = _nudge_state(path)
    now = time.time()
    if 0 <= now - state["checked"] < NUDGE_INTERVAL:
        return None
    # Record the attempt first, so a slow or unreachable server costs at most
    # one check per NUDGE_INTERVAL instead of a timeout on every tool call.
    _save_nudge_state(path, {"checked": now, "notified": state["notified"]})
    sid = str(event["session_id"])
    step = _step_header(read_session_file(sid))
    body = _call(event, clock, "GET", "peek", revive=False, headers=step or None)
    _mark_step_sent(sid, body)
    wakeable = int(str(body.get("wakeable", 0)))
    notify, seen = new_mail(body, state["notified"])
    _save_nudge_state(path, {"checked": time.time(), "notified": seen})
    if not notify:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": STOP_REASON.format(n=wakeable),
        }
    }


def on_stop(event: Event, clock: _Clock) -> dict[str, object] | None:
    result: dict[str, object] | None = None
    try:
        # The peek runs even when stop_hook_active is set (a turn started by
        # idle wake, or one a block kept going), so that turn's last step and
        # branch still reach peers. Only the block is skipped then: never
        # block twice in a row. The branch rides on this peek only when it
        # changed, so an agent's own `git switch` shows by the end of its turn.
        data, branch = _current_branch(event)
        changed = data is not None and data.get("branch_sent") != branch
        query = {"branch": branch} if changed else {}
        step = _step_header(data)  # the turn's last step, if new
        # The title too, if it changed: Claude Code names a session after its
        # first turns, and /rename can come at any time.
        title = session_title(event)
        headers = {**step, **_title_headers(data, title)}
        body = _call(
            event,
            clock,
            "GET",
            "peek",
            revive=False,
            query=query or None,
            headers=headers or None,
        )
        _mark_title_sent(str(event["session_id"]), body, title)
        if changed and "branch" in body:  # an older server ignores it
            _mark_branch_sent(str(event["session_id"]), branch)
        _mark_step_sent(str(event["session_id"]), body)
        if not event.get("stop_hook_active"):
            wakeable = int(str(body.get("wakeable", 0)))
            if wakeable > 0:
                reason = STOP_BLOCK_REASON.format(n=wakeable)
                result = {"decision": "block", "reason": reason}
    finally:
        # A block keeps the turn going; anything else ends it.
        if result is None and _agent(event) == "codex":
            end_turn(str(event["session_id"]))
        if result is not None:
            # Printed by main() if the waiting post below runs past the deadline.
            event["_kampung_output"] = result
        # After the peek and the block, so a slow waiting post never eats
        # their time.
        _waiting_step("Stop", lambda: _clear_waiting(event, clock))
    return result


def peek_only(event: Event, clock: _Clock) -> dict[str, object] | None:
    """One peek for the session in the session file, or None when there is no
    file or the server refuses. Never registers: a file change must not bring
    an ended session back."""
    data = read_session_file(str(event["session_id"]))
    if data is None:
        return None
    path = f"/v1/sessions/{data['session']}/peek"
    status, body = api("GET", path, None, clock.timeout())
    if status != 200:
        return None
    if "wakeable" not in body:  # empty, or a proxy's own page: not "no mail"
        raise HookError(f"GET {path}: not a peek answer")
    return body


def peek_for_wake(event: Event, clock: _Clock) -> dict[str, object] | None:
    """peek_only, tried again after a network error, a 5xx or a garbled answer, up to
    WAKE_PEEK_TRIES times; the last such error is raised. None (no session file,
    or the server refused) is never retried."""
    error: HookError | None = None
    for _ in range(WAKE_PEEK_TRIES):
        try:
            return peek_only(event, clock)
        except HookError as e:
            error = e
    assert error is not None
    raise error


def on_cwd_changed(event: Event, clock: _Clock) -> dict[str, object] | None:
    # Claude Code drops the watch when the working directory changes.
    return watch_output(event, "CwdChanged")


def _same_file(a: str, b: Path) -> bool:
    def norm(path: str) -> str:
        return os.path.normcase(os.path.realpath(path))

    return norm(a) == norm(str(b))


def on_file_changed(event: Event, clock: _Clock) -> dict[str, object] | None:
    """Two hooks share this event. The plain one returns the watch again,
    because another hook's own watch list replaces ours. The --wake one (an
    asyncRewake hook) answers a change to this session's wake file: it acks
    the token, then wakes the session when wakeable mail waits."""
    if not event.get("_kampung_wake"):
        return watch_output(event, "FileChanged")
    sid = event.get("session_id")
    changed = event.get("file_path")
    if not isinstance(sid, str) or not isinstance(changed, str):
        return None
    if not idle_wake_on(_agent(event), sid) or not _same_file(changed, wake_path(sid)):
        return None
    # Ack first: a change that was not acked never also wakes, and the
    # adapter's fallback cannot double it.
    write_ack(sid)
    # What `main` wakes with if the deadline passes before this returns. It is
    # never cleared on the way to a wake, so a worker that is a moment from
    # raising Wake at the deadline still leaves it set.
    event[WAKE_PENDING] = WAKE_BLIND_REASON
    try:
        body = peek_for_wake(event, clock)
    except HookError:
        # The adapter saw wakeable mail and the ack is written: a wake lost
        # here is lost for good, while a spurious one costs an empty inbox.
        raise Wake(WAKE_BLIND_REASON) from None
    wakeable = int(str(body.get("wakeable", 0))) if body else 0
    if wakeable > 0:
        raise Wake(STOP_BLOCK_REASON.format(n=wakeable))
    event[WAKE_PENDING] = None  # no mail: nothing to wake for
    return None


def on_session_end(event: Event, clock: _Clock) -> None:
    sid = str(event["session_id"])
    job = _agent(event) == "codex" and codex_job(sid)
    if job and read_session_file(sid) is None:
        _job_path(sid).unlink(missing_ok=True)
        return  # it never called a Kampung tool: nothing to end
    _nudge_path(event).unlink(missing_ok=True)
    end_turn(sid)
    delete_wake_files(sid)
    shutil.rmtree(waiting_dir(sid), ignore_errors=True)
    data = _session(event)
    # Local cleanup first: if the HTTP call outlives the deadline, the file
    # must not be left behind for an ended session.
    delete_session_file(sid)
    path = f"/v1/sessions/{data['session']}/end"
    status, _ = api("POST", path, None, clock.timeout())
    # Last: a job whose session did not end must not become wakeable. The
    # sweep removes a marker left behind.
    if job and status < 500:
        _job_path(sid).unlink(missing_ok=True)


HANDLERS: dict[str, Callable[[Event, _Clock], dict[str, object] | None]] = {
    "SessionStart": on_session_start,
    "UserPromptSubmit": on_user_prompt,
    "Stop": on_stop,
    "PostToolUse": on_post_tool_use,
    "PermissionRequest": on_permission_request,
    "SessionEnd": on_session_end,
    "CwdChanged": on_cwd_changed,
    "FileChanged": on_file_changed,
}


def _roll_log(path: Path) -> None:
    try:
        if path.stat().st_size >= LOG_MAX_BYTES:
            os.replace(path, path.with_name("hooks.log.1"))
    except OSError:
        pass  # no log yet, or another hook is rolling or holding it


def _log(name: str, error: BaseException) -> None:
    try:
        cache_dir().mkdir(parents=True, exist_ok=True)
        path = cache_dir() / "hooks.log"
        _roll_log(path)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with open(path, "a") as f:
            f.write(f"{stamp} {name}: {type(error).__name__}: {error}\n")
    except OSError:
        pass


def log_from_adapter(name: str, error: BaseException) -> None:
    """The adapter's failures, kept out of hooks.log on a machine with no
    config.json: Codex's daemon can keep an adapter running after `kampung-mcp
    uninstall`, and its errors must not bring the log back. A hook, which only
    runs while it is installed, still logs a missing config (see _log)."""
    if (config_dir() / "config.json").exists():
        _log(name, error)


def main(argv: list[str] | None = None, stdin: TextIO | None = None) -> int:
    """Run one hook event. Prints at most one JSON object and exits 0, except
    that the wake hook exits 2 with its reason on stderr (see Wake).

    A handler may leave a result in event["_kampung_output"] before it calls
    the server; that result is printed when the handler then fails or passes
    the deadline.

    The handler runs in a daemon thread so that anything the HTTP timeouts do
    not bound (DNS lookups, ps, git) is still cut off at the deadline.
    Unknown arguments are ignored, so a stray `|| true` cannot break a hook.
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--agent", default="claude-code")
    parser.add_argument("--idle-wake", action="store_true")
    parser.add_argument("--wake", action="store_true")
    args, _ = parser.parse_known_args(sys.argv[1:] if argv is None else argv)
    agent = args.agent if args.agent in AGENTS else "claude-code"
    deadline = HOOK_DEADLINE
    name = "unknown"
    result: list[dict[str, object] | None] = []
    errors: list[BaseException] = []
    event: Any = None
    printed = False
    try:
        event = json.load(stdin or sys.stdin)
        if not isinstance(event, dict):
            raise HookError("hook input is not a JSON object")
        name = str(event.get("hook_event_name", "unknown"))
        if args.wake and name == "FileChanged":
            deadline = WAKE_DEADLINE
        handler = HANDLERS.get(name)
        if handler is None:
            return 0
        event.pop("_kampung_output", None)  # only a handler may set it
        event.pop(WAKE_PENDING, None)
        event["_kampung_agent"] = agent
        event["_kampung_idle_wake"] = args.idle_wake
        event["_kampung_wake"] = args.wake
        if agent == "codex" and name == "SessionEnd":
            deadline = CODEX_END_DEADLINE
        clock = _Clock(deadline)
        load_config()  # report a broken config before anything else

        def run(event: Event) -> None:
            # Its own argument: a thread that starts after the deadline must
            # not pick up the copy made below.
            try:
                # SessionEnd still runs: it ends a session the adapter made.
                if name != "SessionEnd" and agent == "codex":
                    if is_codex_job(event):
                        mark_codex_job(str(event["session_id"]))
                        return
                    unmark_codex_job(event)
                result.append(handler(event, clock))
            except BaseException as e:  # noqa: BLE001 - reported below
                errors.append(e)

        worker = threading.Thread(target=run, args=(event,), daemon=True)
        worker.start()
        worker.join(deadline)
        if worker.is_alive():
            # Decide once: the worker may still write to the event it holds,
            # so the turn check and the fallback print below read one copy.
            event = dict(event)
            owed = event.get(WAKE_PENDING)
            if args.wake and isinstance(owed, str):
                raise Wake(owed)
            if (
                agent == "codex"
                and name == "Stop"
                and "session_id" in event
                and event.get("_kampung_output") is None
            ):
                end_turn(str(event["session_id"]))  # no block printed: turn over
            raise HookError("hook deadline passed")
        if errors:
            raise errors[0]
        if result and result[0] is not None:
            printed = True
            print(json.dumps(result[0]))
    except Wake as wake:
        try:
            print(str(wake), file=sys.stderr)
        except (OSError, ValueError):
            return 0  # nowhere to put the reason: do not wake without one
        return 2
    except Exception as e:  # noqa: BLE001 - a hook must never fail the agent
        _log(name, e)
        pending = event.get("_kampung_output") if isinstance(event, dict) else None
        if pending is not None and not printed:
            try:
                print(json.dumps(pending))
            except Exception:  # noqa: BLE001 - nothing left to report to
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
