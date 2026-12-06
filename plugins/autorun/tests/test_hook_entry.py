#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tests for hooks/hook_entry.py and daemon.py bootstrap

TDD-driven tests for hook entry point and daemon bootstrap functionality.
"""
import json
import time
import io
import builtins
import os
import socket
import subprocess
import sys
import importlib.util
import types
from pathlib import Path

import pytest

from e2e_support import (
    LIVE_INSTALL_CHECKS_SKIP,
    live_install_checks_enabled,
    live_install_missing,
    real_home,
)
from autorun.platforms import hook_platforms as _hook_platforms


# =============================================================================
# Paths
# =============================================================================

PLUGIN_ROOT = Path(__file__).parent.parent
HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "hook_entry.py"


def stage_daemon_endpoint(tmp_path: Path):
    """Make a daemon look live and return the address a client should reach.

    The two IPC shapes are staged the same way hook_entry reads them: a socket
    file where AF_UNIX exists, a port file where it does not. Tests assert
    against the returned address rather than hardcoding a path, so the same
    test body covers both platforms.
    """
    if hasattr(socket, "AF_UNIX"):
        unix_socket = tmp_path / "daemon.sock"
        unix_socket.touch()
        return str(unix_socket)
    (tmp_path / "daemon.port").write_text("49999", encoding="utf-8")
    (tmp_path / "daemon.token").write_text(STAGED_TOKEN, encoding="utf-8")
    return ("127.0.0.1", 49999)


STAGED_TOKEN = "staged-token"


def write_fake_cli(
    directory: Path,
    *,
    name: str = "autorun",
    stdout: str = "",
    stderr: str = "",
    exit_code: int = 0,
    sleep_seconds: int = 0,
) -> Path:
    """Write a stub `autorun` the running platform can actually execute.

    POSIX gets a /bin/sh script with the executable bit set. Windows gets a
    .cmd, because chmod is a no-op there and CreateProcess will not run a file
    whose only claim to being executable is a shebang -- try_cli then never
    spawned anything, never reached its SystemExit, and ten tests reported
    "DID NOT RAISE" for a stub that had simply not run.

    This is the only place that difference lives; callers pass behaviour, not
    a script, and never branch on the platform themselves.
    """
    if os.name == "nt":
        path = directory / f"{name}.cmd"
        lines = ["@echo off"]
        if sleep_seconds:
            # No sleep.exe on a bare runner; ping loops back once per second.
            lines.append(f"ping -n {sleep_seconds + 1} 127.0.0.1 >nul")
        if stdout:
            lines.append(f"echo|set /p={_cmd_quote(stdout)}")
        if stderr:
            # The redirect goes first: `echo text 1>&2` echoes the space
            # before the operator too, which showed up as a trailing space
            # in the captured stderr.
            lines.append(f"1>&2 echo {_cmd_quote(stderr)}")
        lines.append(f"exit /b {exit_code}")
        path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
        return path

    path = directory / name
    lines = ["#!/bin/sh"]
    if sleep_seconds:
        lines.append(f"sleep {sleep_seconds}")
    if stdout:
        lines.append(f"printf '%s' {_sh_quote(stdout)}")
    if stderr:
        lines.append(f"printf '%s\\n' {_sh_quote(stderr)} >&2")
    lines.append(f"exit {exit_code}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _sh_quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _cmd_quote(text: str) -> str:
    """cmd.exe has no quoting that survives these characters; escape them."""
    for char in "^&<>|":
        text = text.replace(char, "^" + char)
    return text


def _isolated_interpreter(tmp_path: Path) -> str:
    """A python whose bin directory carries no `autorun` sibling.

    get_autorun_bin resolves the binary beside sys.executable first, so a
    subprocess test that stages its own fake `autorun` on PATH must not run
    hook_entry with the workspace venv's interpreter — the real sibling would
    win and the staged fake would never execute. hook_entry is stdlib-only by
    design, so a bare symlink outside any venv is a complete interpreter for
    it, and sys.executable inside the child is the symlink's own path.
    """
    # The interpreter that created this venv already satisfies the
    # requirement and needs no filesystem trick: it lives outside the venv, so
    # no autorun sits beside it. The previous symlink was not portable --
    # Windows resolves an interpreter's home from its own path, so a link in
    # an unrelated directory produced "failed to locate pyvenv.cfg" and three
    # tests failed before reaching what they meant to check.
    base = getattr(sys, "_base_executable", None)
    if base and base != sys.executable:
        base_dir = Path(base).parent
        if not any((base_dir / n).exists() for n in ("autorun", "autorun.exe")):
            return base

    link = tmp_path / Path(sys.executable).name
    link.symlink_to(sys.executable)
    return str(link)
SRC_DIR = PLUGIN_ROOT / "src"
DAEMON_PY = PLUGIN_ROOT / "src" / "autorun" / "daemon.py"


def load_hook_entry_module():
    """Load hook_entry.py as an importable module for direct function tests."""
    spec = importlib.util.spec_from_file_location("autorun_hook_entry_test", HOOK_ENTRY)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


# =============================================================================
# Test: hook_entry.py Structure
# =============================================================================


class TestHookEntryStructure:
    """Verify hook_entry.py has required structure."""

    def test_exists(self):
        """hook_entry.py exists in hooks directory."""
        assert HOOK_ENTRY.exists()

    def test_has_shebang(self):
        """hook_entry.py has Python shebang."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert content.startswith("#!/usr/bin/env python3")

    def test_has_main_function(self):
        """hook_entry.py has main() function."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "def main()" in content

    def test_has_entry_point(self):
        """hook_entry.py has if __name__ == '__main__' block."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert 'if __name__ == "__main__":' in content

    def test_has_fail_open_function(self):
        """hook_entry.py has fail_open() for error handling."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "def fail_open(" in content

    def test_has_try_cli_function(self):
        """hook_entry.py has try_cli() for CLI-first execution."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "def try_cli(" in content

    def test_has_run_fallback_function(self):
        """hook_entry.py has run_fallback() for direct import fallback."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "def run_fallback(" in content

    def test_has_get_src_dir_fallback(self):
        """hook_entry.py has get_src_dir() for when PLUGIN_ROOT missing."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "def get_src_dir(" in content


# =============================================================================
# Test: hook_entry.py Execution Priority
# =============================================================================


class TestHookEntryExecutionPriority:
    """Verify hook_entry.py tries CLI first, then plugin root, then relative."""

    def test_uses_shutil_which_for_cli(self):
        """hook_entry.py uses shutil.which to find CLI."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "shutil.which" in content

    def test_cli_checked_before_fallback(self):
        """main() tries CLI before fallback."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        # Check order: try_cli should be called first in main()
        main_idx = content.find("def main()")
        assert "try_cli(" in content[main_idx:]

    def test_has_timeout_constant(self):
        """hook_entry.py has HOOK_TIMEOUT constant."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "HOOK_TIMEOUT" in content

    def test_main_prefers_direct_daemon_before_cli(self, monkeypatch):
        """A healthy daemon avoids spawning a second Python interpreter."""
        hook_entry = load_hook_entry_module()
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "echo ok"},
            }
        )
        monkeypatch.setattr(hook_entry.sys, "stdin", io.StringIO(payload))
        monkeypatch.setattr(hook_entry.sys, "argv", ["hook_entry.py", "--cli", "codex"])
        monkeypatch.setattr(
            hook_entry,
            "get_autorun_bin",
            lambda: Path("/tmp/plugin/.venv/bin/autorun"),
        )
        monkeypatch.setattr(hook_entry, "try_daemon", lambda *_args: (True, 0))
        monkeypatch.setattr(
            hook_entry.subprocess,
            "run",
            lambda *_args, **_kwargs: pytest.fail(
                "healthy daemon fast path must not spawn CLI"
            ),
        )

        with pytest.raises(SystemExit) as exc:
            hook_entry.main()

        assert exc.value.code == 0

    def test_direct_daemon_injects_context_and_emits_response(
        self, tmp_path, monkeypatch, capsys
    ):
        """Fast IPC preserves daemon routing metadata and Codex denial JSON."""
        hook_entry = load_hook_entry_module()
        monkeypatch.setattr(hook_entry.time, "time", lambda: 1000.0)
        monkeypatch.setattr(hook_entry, "_HOOK_STARTED_MONOTONIC", 2000.0)
        monkeypatch.setattr(hook_entry.time, "monotonic", lambda: 2000.0)
        expected_address = stage_daemon_endpoint(tmp_path)
        sent = bytearray()

        class FakeSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def settimeout(self, timeout):
                assert timeout == pytest.approx(hook_entry.hook_timeout_for_cli("codex") - 0.3, abs=0.001)

            def connect(self, address):
                assert address == expected_address

            def sendall(self, data):
                sent.extend(data)

            def recv(self, _size):
                response = {
                    "decision": "block",
                    "hookSpecificOutput": {
                        "permissionDecision": "deny",
                        "permissionDecisionReason": "blocked by test",
                    },
                }
                return (json.dumps(response) + "\n").encode()

        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path))
        monkeypatch.setattr(hook_entry.socket, "socket", lambda *_args: FakeSocket())
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "rm test"},
                "cli_type": "codex",
            }
        )

        handled, exit_code = hook_entry.try_daemon(payload, "codex")

        assert handled is True and exit_code == 0
        *preamble, request = bytes(sent).decode().splitlines()
        # Loopback carries the daemon's token first; a Unix socket nothing.
        assert preamble == ([] if hasattr(socket, "AF_UNIX") else [STAGED_TOKEN])
        forwarded = json.loads(request)
        assert forwarded["cli_type"] == "codex"
        assert forwarded["_pid"] == os.getppid()
        assert forwarded["_cwd"] == os.getcwd()
        # The daemon skips a request whose hook already stopped waiting.
        deadline = forwarded[hook_entry.HOOK_DEADLINE_PAYLOAD_KEY]
        assert 0 < deadline - time.time() <= hook_entry.hook_timeout_for_cli("codex")
        assert json.loads(capsys.readouterr().out)["decision"] == "block"

    @pytest.mark.parametrize("supplied", [None, 1000.05])
    def test_direct_failure_keeps_the_remaining_guard_budget(self, tmp_path, monkeypatch, supplied):
        hook_entry = load_hook_entry_module()
        stage_daemon_endpoint(tmp_path)
        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path))
        monkeypatch.setattr(hook_entry.time, "time", lambda: 1000.0)
        monkeypatch.setattr(hook_entry, "_HOOK_STARTED_MONOTONIC", 2000.0)
        monkeypatch.setattr(hook_entry.time, "monotonic", lambda: 2000.0)
        monkeypatch.setattr(hook_entry, "hook_timeout_for_cli", lambda cli: 1.0)
        observed = []
        def local(payload, *args, **kwargs):
            observed.append(payload[hook_entry.HOOK_DEADLINE_PAYLOAD_KEY])
            return 0
        monkeypatch.setattr(hook_entry, "_try_degraded_tool", local)
        class Socket:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def settimeout(self, timeout): pass
            def connect(self, address): pass
            def sendall(self, data): pass
            def recv(self, _size):
                return (json.dumps({"reason": "arbitrary text", "_autorun_failure_code": "daemon_dispatch_timeout"}) + "\n").encode()
        monkeypatch.setattr(hook_entry.socket, "socket", lambda *args: Socket())
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash"}
        if supplied is not None:
            payload[hook_entry.HOOK_DEADLINE_PAYLOAD_KEY] = supplied
        assert hook_entry.try_daemon(json.dumps(payload), "claude") == (True, 0)
        assert observed == [1001.0 if supplied is None else supplied]

    def test_direct_daemon_unavailable_uses_existing_cli_fallback(
        self, tmp_path, monkeypatch
    ):
        """A missing socket is recoverable and leaves bootstrap behavior intact."""
        hook_entry = load_hook_entry_module()
        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path))

        assert hook_entry.try_daemon("{}", "codex") == (False, 0)

    def test_direct_daemon_timeout_fails_closed_without_cli_replay(
        self, tmp_path, monkeypatch, capsys
    ):
        """A connected but stalled permission gate is not sent a second time."""
        hook_entry = load_hook_entry_module()
        stage_daemon_endpoint(tmp_path)

        class TimeoutSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def settimeout(self, _timeout):
                return None

            def connect(self, _address):
                return None

            def sendall(self, _data):
                return None

            def recv(self, _size):
                raise socket.timeout

        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path))
        monkeypatch.setattr(hook_entry.socket, "socket", lambda *_args: TimeoutSocket())
        payload = json.dumps({"hook_event_name": "PreToolUse", "cli_type": "codex", "tool_name": "Bash", "tool_input": {"command": "rm -rf victim"}})

        assert hook_entry.try_daemon(payload, "codex") == (True, 0)
        response = json.loads(capsys.readouterr().out)
        assert response["decision"] == "block"
        # Busy or stuck: the client's own wording, so the agent gets one
        # answer however the hook reached the daemon.
        reason = response["hookSpecificOutput"]["permissionDecisionReason"]
        assert "[AR_EVENT_V1:daemon_response_timeout]" in reason
        assert "trash" in reason
        assert "degraded_decision" in reason

    def test_daemon_closing_without_an_answer_says_retry(self, tmp_path, monkeypatch, capsys):
        """A daemon that closes the connection unanswered is restarting or
        exiting; the next hook reaches its replacement, so this is not a
        failure that needs a person."""
        hook_entry = load_hook_entry_module()
        stage_daemon_endpoint(tmp_path)

        class ClosedSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def settimeout(self, _timeout):
                return None

            def connect(self, _address):
                return None

            def sendall(self, _data):
                return None

            def recv(self, _size):
                return b""

        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path))
        monkeypatch.setattr(hook_entry.socket, "socket", lambda *_args: ClosedSocket())
        payload = json.dumps({"hook_event_name": "PreToolUse", "cli_type": "codex", "tool_name": "Bash", "tool_input": {"command": "rm -rf victim"}})

        assert hook_entry.try_daemon(payload, "codex") == (True, 0)

        reason = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecisionReason"]
        assert "retry when it recovers" in reason
        assert "trash" in reason
        assert hook_entry._INTERVENTION_GUIDANCE not in reason

    def test_connected_daemon_invalid_response_fails_closed(self, tmp_path, monkeypatch, capsys):
        """A processed permission event is never replayed after malformed output."""
        hook_entry = load_hook_entry_module()
        stage_daemon_endpoint(tmp_path)

        class InvalidResponseSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def settimeout(self, _timeout):
                return None

            def connect(self, _address):
                return None

            def sendall(self, _data):
                return None

            def recv(self, _size):
                return b"not-json\n"

        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path))
        monkeypatch.setattr(
            hook_entry.socket, "socket", lambda *_args: InvalidResponseSocket()
        )
        payload = json.dumps({"hook_event_name": "PreToolUse", "cli_type": "codex", "tool_name": "Bash", "tool_input": {"command": "rm -rf victim"}})

        assert hook_entry.try_daemon(payload, "codex") == (True, 0)
        response = json.loads(capsys.readouterr().out)
        assert response["decision"] == "block"
        reason = response["hookSpecificOutput"]["permissionDecisionReason"]
        assert "degraded_decision" in reason
        assert "trash" in reason

    @pytest.mark.parametrize("cli_type", sorted(p.name for p in _hook_platforms()))
    def test_connected_daemon_invalid_lifecycle_response_uses_native_noop(
        self, tmp_path, monkeypatch, capsys, cli_type
    ):
        """Malformed lifecycle replies never leak Claude fields to other CLIs.

        Pinned over every hook platform against the registry's
        ``response_for_unhandled_hook`` so a Pi variant or OpenCode cannot
        silently inherit another harness's no-op. Claude is the one explicit
        exception: its fail-open path emits ``{"continue": true}``, which
        Claude Code accepts alongside the empty object.
        """
        from autorun.platforms import platform_for

        expected = (
            {"continue": True}
            if cli_type == "claude"
            else platform_for(cli_type).hook_protocol.response_for_unhandled_hook()
        )
        hook_entry = load_hook_entry_module()
        stage_daemon_endpoint(tmp_path)

        class InvalidResponseSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def settimeout(self, _timeout):
                return None

            def connect(self, _address):
                return None

            def sendall(self, _data):
                return None

            def recv(self, _size):
                return b"not-json\n"

        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path))
        monkeypatch.setattr(
            hook_entry.socket, "socket", lambda *_args: InvalidResponseSocket()
        )
        payload = json.dumps(
            {"hook_event_name": "SessionStart", "cli_type": cli_type}
        )

        with pytest.raises(SystemExit) as exc:
            hook_entry.try_daemon(payload, cli_type)

        assert exc.value.code == 0
        response = json.loads(capsys.readouterr().out)
        if cli_type == "claude":
            assert response["continue"] is True
        else:
            assert _without_failure_message(response, expected) == expected

    def test_hook_timeout_is_platform_specific(self):
        """Hook wrapper budgets must match CONFIG when autorun imports work."""
        from autorun.config import CONFIG

        hook_entry = load_hook_entry_module()

        for cli_type, timeout in CONFIG["hook_wrapper_timeouts_seconds"].items():
            assert hook_entry.hook_timeout_for_cli(cli_type) == timeout
        assert hook_entry.hook_timeout_for_cli("unknown") == hook_entry.hook_timeout_for_cli("claude")

    def test_hook_timeout_follows_the_user_config_file(self, tmp_path, monkeypatch):
        """client.py budgets with the file's hook_wrapper_timeouts_seconds; a
        wrapper that ignored it killed requests the client still had time for."""
        from autorun.config import apply_user_config, default_config

        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path))
        (tmp_path / "autorun.config.json").write_text(
            json.dumps({"hook_wrapper_timeouts_seconds": {"claude": 7.5}}), encoding="utf-8"
        )
        resolved = apply_user_config(default_config())["hook_wrapper_timeouts_seconds"]
        hook_entry = load_hook_entry_module()

        assert resolved["claude"] == 7.5
        for cli_type, timeout in resolved.items():
            assert hook_entry.hook_timeout_for_cli(cli_type) == timeout

    @pytest.mark.parametrize("cli_type", ["claude", "gemini", "codex", "pi", "prime", "opencode"])
    def test_a_lifecycle_timeout_tells_the_user_it_timed_out(self, capsys, cli_type):
        """A timed-out Stop lets the agent go; the user must see why.

        These used to get a bare no-op, the same reply as a hook that ran and
        had nothing to say, so neither a user nor a failing test could tell
        that autorun never decided. Qwen's Stop keeps only decision/reason and
        Antigravity's carries it in reason; both are covered by
        test_wrapper_fail_open_tells_the_user_what_the_client_path_would.
        """
        hook_entry = load_hook_entry_module()

        with pytest.raises(SystemExit) as exc:
            hook_entry.fail_after_cli_timeout(cli_type, "Stop")

        assert exc.value.code == 0
        response = json.loads(capsys.readouterr().out)
        assert response["continue"] is True
        timeout = f"{hook_entry.hook_timeout_for_cli(cli_type):g}s"
        assert response["systemMessage"] == f"[autorun] autorun CLI timed out after {timeout}"

    @pytest.mark.parametrize(
        ("event", "expected"),
        [("Stop", {"decision": "", "reason": "TIMEOUT"}),
         ("SubagentStop", {"decision": "", "reason": "TIMEOUT"}),
         ("PostToolUse", {})],
    )
    def test_an_antigravity_lifecycle_timeout_is_event_native(self, capsys, event, expected):
        """fail_open_for_cli printed {} for every Antigravity event, while the
        registry and the daemon fast path answer Stop with {"decision": ""}."""
        hook_entry = load_hook_entry_module()

        with pytest.raises(SystemExit) as exc:
            hook_entry.fail_after_cli_timeout("antigravity", event)

        assert exc.value.code == 0
        timeout = f"{hook_entry.hook_timeout_for_cli('antigravity'):g}s"
        message = f"[autorun] autorun CLI timed out after {timeout}"
        expected = {k: message if v == "TIMEOUT" else v for k, v in expected.items()}
        assert json.loads(capsys.readouterr().out) == expected

    def test_the_stdlib_no_op_matches_the_registry_for_every_platform_and_event(self):
        """hook_entry cannot import the registry, so its copy is pinned here.

        None means "print nothing", which is what the client does with the
        registry's {} when the protocol does not require JSON.
        """
        from autorun.platforms import PLATFORMS

        hook_entry = load_hook_entry_module()
        for name, platform in PLATFORMS.items():
            protocol = platform.hook_protocol
            events = (
                set(platform.native_hook_events)
                | set(platform.installed_hook_events)
                | set(platform.autorun_to_harness_cli_events)
                | set(platform.autorun_to_harness_cli_events.values())
                | {"PreToolUse", "Stop", "SubagentStop", "unknown"}
            )
            for event in sorted(events):
                expected = protocol.response_for_unhandled_hook(event)
                printed = expected if expected or protocol.requires_json_for_unhandled_hook else None
                assert hook_entry._unhandled_response(name, event) == printed, (name, event)

    def test_hook_timeout_hot_path_does_not_import_autorun(self, monkeypatch):
        """Short-lived wrappers read the contract mirror without package startup."""
        hook_entry = load_hook_entry_module()
        original_import = builtins.__import__

        def reject_autorun(name, *args, **kwargs):
            if name == "autorun" or name.startswith("autorun."):
                pytest.fail(f"hot timeout lookup imported {name}")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", reject_autorun)

        assert hook_entry.hook_timeout_for_cli("codex") == 5.0

    def test_antigravity_is_accepted_cli_type(self):
        """Antigravity hooks must not fall back to the wrong CLI identity."""
        hook_entry = load_hook_entry_module()

        assert "antigravity" in hook_entry._VALID_CLI_TYPES

    def test_explicit_installed_event_overrides_unknown_payload_event(self, monkeypatch):
        """The command is trusted installer data; payload event text is not."""
        hook_entry = load_hook_entry_module()
        monkeypatch.setattr(
            hook_entry.sys,
            "argv",
            ["hook_entry.py", "--cli", "claude", "--event", "PreToolUse"],
        )
        monkeypatch.setattr(
            hook_entry.sys,
            "stdin",
            io.StringIO(json.dumps({"hook_event_name": "FutureUnknownEvent"})),
        )

        assert hook_entry._peek_event_name() == "PreToolUse"
        assert hook_entry.is_tool_gate_event(hook_entry._peek_event_name())

    def test_antigravity_entry_injects_manifest_event_and_common_aliases(
        self, monkeypatch
    ):
        """Native stdin omits its event; the installed command supplies it."""
        hook_entry = load_hook_entry_module()
        monkeypatch.setattr(
            hook_entry.sys,
            "argv",
            ["hook_entry.py", "--cli", "antigravity", "--event", "PreToolUse"],
        )
        payload = hook_entry.prepare_hook_payload(
            {
                "conversationId": "conversation",
                "workspacePaths": ["/workspace/project"],
                "transcriptPath": "/tmp/transcript.jsonl",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "rm -rf build"},
                },
            },
            "antigravity",
        )

        assert payload["hook_event_name"] == "PreToolUse"
        assert payload["cli_type"] == "antigravity"
        assert payload["transcript_path"] == "/tmp/transcript.jsonl"
        assert payload["cwd"] == "/workspace/project"

    def test_autorun_bin_resolves_beside_the_running_interpreter(self, tmp_path, monkeypatch):
        """A venv python running this file must find the autorun beside it.

        Without this tier, resolution depends on the LAUNCHER: outside uv no
        CLAUDE_PLUGIN_ROOT is set, the plugin-local .venv probe misses (the
        source tree keeps one workspace venv at the repo root, not under
        plugins/autorun), and the global ~/.local/bin/autorun wins — which
        `_can_use_direct_daemon` rejects, so every event pays a second
        interpreter: the measured 177 ms cliff against the ~50 ms fast path.
        """
        hook_entry = load_hook_entry_module()
        venv_bin = tmp_path / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").touch()
        (venv_bin / "autorun").touch()
        # hook_entry imports the real sys module, so this patches (and
        # monkeypatch restores) the interpreter-wide value for the test body.
        monkeypatch.setattr(hook_entry.sys, "executable", str(venv_bin / "python"))

        resolved = hook_entry.get_autorun_bin()

        assert resolved == venv_bin / "autorun"
        assert hook_entry._can_use_direct_daemon(resolved), (
            "the interpreter-sibling binary must qualify for the direct-daemon fast path"
        )

    def test_direct_daemon_fast_path_honors_explicit_disable(
        self, tmp_path, monkeypatch
    ):
        """Isolated hooks must not connect merely because a socket exists."""
        hook_entry = load_hook_entry_module()
        autorun_bin = tmp_path / ".venv" / "bin" / "autorun"
        autorun_bin.parent.mkdir(parents=True)
        autorun_bin.touch()
        monkeypatch.setenv("AUTORUN_USE_DAEMON", "0")

        assert hook_entry._can_use_direct_daemon(autorun_bin) is False

    def test_autorun_bin_falls_back_to_the_workspace_root_venv(self, tmp_path, monkeypatch):
        """The source-tree shape: one uv workspace venv at the repo root.

        hook_entry lives at <repo>/plugins/autorun/hooks/hook_entry.py and the
        workspace venv at <repo>/.venv — two levels above the plugin root.
        Resolving it relative to this file keeps the fast path reachable with
        no launcher environment at all.
        """
        hook_entry = load_hook_entry_module()
        repo = tmp_path / "repo"
        plugin_root = repo / "plugins" / "autorun"
        plugin_root.mkdir(parents=True)
        workspace_bin = repo / ".venv" / "bin"
        workspace_bin.mkdir(parents=True)
        (workspace_bin / "autorun").touch()

        monkeypatch.setattr(hook_entry.sys, "executable", str(tmp_path / "nowhere" / "python"))
        monkeypatch.setattr(hook_entry, "get_plugin_root", lambda: str(plugin_root))

        resolved = hook_entry.get_autorun_bin()

        assert resolved == workspace_bin / "autorun"
        assert hook_entry._can_use_direct_daemon(resolved)

    def test_autorun_bin_resolves_beside_a_windows_interpreter(self, tmp_path, monkeypatch):
        """The same tier-1 rule, in the layout Windows actually produces.

        A Windows venv puts executables in Scripts/ and suffixes them .exe, so
        `Path(sys.executable).with_name("autorun")` named a file that never
        exists there. Tier 1 could not match, and resolution fell through to
        the global binary that _can_use_direct_daemon rejects: every hook on
        Windows paid the second interpreter this tier exists to avoid.
        """
        hook_entry = load_hook_entry_module()
        scripts = tmp_path / ".venv" / "Scripts"
        scripts.mkdir(parents=True)
        (scripts / "python.exe").touch()
        (scripts / "autorun.exe").touch()
        monkeypatch.setattr(hook_entry.sys, "executable", str(scripts / "python.exe"))

        resolved = hook_entry.get_autorun_bin()

        assert resolved == scripts / "autorun.exe"
        assert hook_entry._can_use_direct_daemon(resolved), (
            "a Windows plugin-local venv binary must reach the fast path too"
        )

    def test_autorun_bin_falls_back_to_a_windows_workspace_venv(self, tmp_path, monkeypatch):
        """Tier 3 in the Windows layout: <repo>/.venv/Scripts/autorun.exe."""
        hook_entry = load_hook_entry_module()
        repo = tmp_path / "repo"
        plugin_root = repo / "plugins" / "autorun"
        plugin_root.mkdir(parents=True)
        scripts = repo / ".venv" / "Scripts"
        scripts.mkdir(parents=True)
        (scripts / "autorun.exe").touch()

        monkeypatch.setattr(
            hook_entry.sys, "executable", str(tmp_path / "nowhere" / "python.exe")
        )
        monkeypatch.setattr(hook_entry, "get_plugin_root", lambda: str(plugin_root))

        resolved = hook_entry.get_autorun_bin()

        assert resolved == scripts / "autorun.exe"
        assert hook_entry._can_use_direct_daemon(resolved)

    def test_a_global_binary_is_still_refused_by_the_direct_daemon_check(self, tmp_path):
        """Accepting the Windows shape must not accept everything.

        The fast path is limited to a complete plugin-local installation; a
        global install is exactly what tiers 1-3 exist to beat.
        """
        hook_entry = load_hook_entry_module()
        for candidate in (
            tmp_path / "usr" / "local" / "bin" / "autorun",
            tmp_path / "Program Files" / "autorun" / "autorun.exe",
            tmp_path / ".venv" / "bin" / "autorunner",
        ):
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.touch()
            assert hook_entry._can_use_direct_daemon(candidate) is False, candidate

    def test_standalone_detector_carries_every_registered_platform(self):
        """hook_entry's detection data is a hand copy; this pins it.

        The bootstrap constraint bars hook_entry from importing the package,
        so `_VALID_CLI_TYPES` and the env/path detection literals are copies
        of `platforms.py` registry data. Nothing else forces the copies to
        move when a platform is added — an eighth harness would silently
        misdetect as the fallback identity. Registry-driven detection
        (`config.detect_cli_type`) needs no such pin.
        """
        from autorun.platforms import PLATFORMS

        hook_entry = load_hook_entry_module()
        assert set(hook_entry._VALID_CLI_TYPES) == set(PLATFORMS)

        source = HOOK_ENTRY.read_text(encoding="utf-8")
        missing = [
            f"{platform.name}: {literal}"
            for platform in PLATFORMS.values()
            for literal in (*platform.detect_env_vars, *platform.detect_path_hints)
            if literal not in source
        ]
        assert not missing, (
            "platform detection literals absent from hook_entry.py's standalone "
            f"detector: {missing}"
        )

    def test_event_sets_are_pinned_to_the_registry(self):
        """Two more stdlib hand copies: which events fail closed, and which
        `--event` values an installed command may carry, including native and
        canonical names from the event translation maps."""
        from autorun.client import _TOOL_GATE_EVENTS
        from autorun.platforms import PLATFORMS

        hook_entry = load_hook_entry_module()
        assert hook_entry._TOOL_GATE_EVENTS == set(_TOOL_GATE_EVENTS)
        assert hook_entry._VALID_EXPLICIT_EVENTS_BY_CLI == {
            name: frozenset((
                *platform.native_hook_events,
                *platform.installed_hook_events,
                *platform.harness_cli_to_autorun_events,
                *platform.harness_cli_to_autorun_events.values(),
                *platform.autorun_to_harness_cli_events,
                *platform.autorun_to_harness_cli_events.values(),
            ))
            for name, platform in PLATFORMS.items()
        }

    @pytest.mark.parametrize("cli_type", sorted(p.name for p in _hook_platforms()))
    def test_tool_gate_fail_closed_matches_canonical_platform_schema(
        self, capsys, cli_type
    ):
        """Every hook backend's fail-closed veto is its registry-owned shape.

        hook_entry.py is a stdlib hand copy, so the only way a Pi variant or
        OpenCode keeps the canonical populated reason (rather than inheriting
        Claude's exit-2 blanking) is a pin over ``hook_platforms()``.
        """
        from autorun.platforms import platform_for, to_harness_cli_event

        hook_entry = load_hook_entry_module()
        event_name = to_harness_cli_event("PreToolUse", cli_type)

        with pytest.raises(SystemExit) as exc:
            hook_entry.fail_closed_tool_gate(
                "broken hook path",
                cli_type=cli_type,
                event_name=event_name,
            )

        captured = capsys.readouterr()
        if cli_type == "claude":
            # Bug #4669 workaround: Claude honors deny only via stderr + exit 2.
            assert exc.value.code == 2
            assert "broken hook path" in captured.err
        else:
            assert exc.value.code == 0
            assert captured.err == ""
        output = json.loads(captured.out)
        # Unrecoverable guidance: no "then retry". A gate that cannot clear
        # must not advise retrying, or every attached session loops on it.
        # See tests/test_hook_bootstrap_deadlock.py for the split.
        reason = (
            "[autorun] broken hook path. Blocking tool use to avoid fail-open. "
            + hook_entry._INTERVENTION_GUIDANCE
        )
        # Composed from the module's own guidance rather than a second copy of
        # the sentence: this test is about the per-harness response *shape*, and
        # a duplicated paragraph made an edit to the wording fail seven backend
        # assertions that had nothing to say about it. The wording itself is
        # pinned in test_hook_bootstrap_deadlock.py, where it is the subject.
        assert "will not help" in reason and "AUTORUN_DISABLE" in reason
        expected = platform_for(cli_type).hook_protocol.fail_closed_pretool_response(
            reason, event_name
        )
        assert output == expected

    def test_qwen_project_dir_precedes_gemini_compat_env(self, monkeypatch):
        """Qwen hooks must not inherit a stale Gemini-compatible project root."""
        hook_entry = load_hook_entry_module()
        monkeypatch.setenv("QWEN_PROJECT_DIR", "/tmp/qwen-project")
        monkeypatch.setenv("GEMINI_PROJECT_DIR", "/tmp/gemini-project")
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp/claude-project")

        assert hook_entry.get_project_dir() == "/tmp/qwen-project"

    def test_debug_values_are_truncated(self):
        """Hook debug logging must not store huge subprocess output."""
        hook_entry = load_hook_entry_module()
        value = "a" * 5000

        shortened = hook_entry._short_debug_value(value, limit=100)

        assert len(shortened) < 300
        assert "omitted" in shortened
        assert shortened.startswith("a" * 50)
        assert shortened.endswith("a" * 50)

    def test_debug_log_rotates_before_append(self, tmp_path, monkeypatch):
        """A large hook debug log must be rotated before appending."""
        hook_entry = load_hook_entry_module()
        monkeypatch.setenv("HOME", str(tmp_path))
        # Path.home() reads USERPROFILE on Windows and HOME elsewhere, so a
        # redirect that sets one name only moves the log on one platform: the
        # rotation happened against the real profile and the assertions below
        # looked at an empty tmp_path.
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path / ".autorun"))
        monkeypatch.setattr(hook_entry, "DEBUG_LOG_MAX_BYTES", 100)

        log_dir = tmp_path / ".autorun"
        log_dir.mkdir()
        active_log = log_dir / "hook_entry_debug.log"
        active_log.write_text("x" * 200, encoding="utf-8")

        hook_entry._append_debug_log("new bounded entry")

        rotated_log = log_dir / "hook_entry_debug.log.1"
        assert rotated_log.exists()
        assert rotated_log.read_text(encoding="utf-8") == "x" * 200
        assert active_log.read_text(encoding="utf-8") == "new bounded entry\n"

    def test_debug_log_follows_autorun_home_not_the_user_home(self, tmp_path, monkeypatch):
        """A redirected AUTORUN_HOME must keep the debug log out of the real home.

        Test hooks run with AUTORUN_HOME in a temp directory and HOME unchanged;
        the log used to read Path.home() and so wrote the developer's live
        ~/.autorun/hook_entry_debug.log on every test run.
        """
        hook_entry = load_hook_entry_module()
        user_home = tmp_path / "home"
        runtime = tmp_path / "runtime" / "nested"
        monkeypatch.setenv("HOME", str(user_home))
        monkeypatch.setenv("USERPROFILE", str(user_home))
        monkeypatch.setenv("AUTORUN_HOME", str(runtime))

        hook_entry._append_debug_log("isolated entry")

        assert (runtime / "hook_entry_debug.log").read_text(encoding="utf-8") == "isolated entry\n"
        assert not (user_home / ".autorun").exists()


# =============================================================================
# Test: hook_entry.py Fail-Open Behavior
# =============================================================================


class TestHookEntryFailOpen:
    """Test fail-open behavior - hooks should never crash Claude."""

    def test_missing_everything_fails_open(self):
        """Missing CLI and PLUGIN_ROOT outputs valid JSON and exits 0."""
        env = os.environ.copy()
        env.pop('CLAUDE_PLUGIN_ROOT', None)
        env['PATH'] = '/nonexistent'  # No CLI available

        result = subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            capture_output=True,
            text=True,
            env=env,
            cwd='/tmp',  # Run from different dir to test relative path
            timeout=10
        )

        # Should exit 0 (not crash)
        assert result.returncode == 0, f"Exit {result.returncode}, stderr: {result.stderr}"

        # Phase 1B: empty stdout = pass-through = implicit allow.
        # This IS the correct fail-open behavior — Claude Code treats no JSON
        # output as implicit allow, same as {"continue": true}.
        output = json.loads(result.stdout) if result.stdout.strip() else {}

        # Should have continue=True (fail-open) — empty dict defaults to True
        assert output.get("continue", True) is True

    def test_invalid_plugin_root_fails_open(self, tmp_path):
        """Invalid CLAUDE_PLUGIN_ROOT outputs valid JSON and exits 0."""
        env = os.environ.copy()
        env['CLAUDE_PLUGIN_ROOT'] = '/nonexistent/path'
        env['PATH'] = '/nonexistent'

        result = subprocess.run(
            [_isolated_interpreter(tmp_path), str(HOOK_ENTRY)],
            capture_output=True,
            text=True,
            env=env,
            cwd='/tmp',
            timeout=10
        )

        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output.get("continue") is True


# =============================================================================
# Test: hook_entry.py Integration
# =============================================================================


class TestHookEntryIntegration:
    """Integration tests with valid environment."""

    def test_runs_with_valid_plugin_root(self):
        """hook_entry.py runs successfully with valid CLAUDE_PLUGIN_ROOT."""
        env = os.environ.copy()
        env['CLAUDE_PLUGIN_ROOT'] = str(PLUGIN_ROOT)

        result = subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            capture_output=True,
            text=True,
            input="{}",
            env=env,
            timeout=10
        )

        assert result.returncode == 0, f"Exit {result.returncode}, stderr: {result.stderr}"

    def test_relative_path_works(self):
        """hook_entry.py can find src via relative path from script location."""
        # Verify the relative path logic works
        hooks_dir = HOOK_ENTRY.parent
        relative_src = hooks_dir.parent / "src"
        assert relative_src.exists(), f"Relative src not found: {relative_src}"
        assert (relative_src / "autorun" / "__main__.py").exists()


# =============================================================================
# Test: try_cli Return Code and Stdin Preservation
# =============================================================================


class TestTryCliRobustness:
    """Test that try_cli checks return codes and stdin is preserved for fallback.

    Bug history:
    - try_cli() returned True even when the subprocess failed (non-zero exit
      code, argparse errors from stale UV tool installs). This
      caused hook_entry.py to exit without printing any JSON → Claude Code
      fail-open → rm/git-reset-hard executed unblocked.
    - hook_entry.py later treated empty successful stdout as failure, but empty
      stdout is the correct implicit-allow response for hooks where no rules
      fired.
    - try_cli() consumed stdin, so if it failed the fallback path
      (run_fallback → run_client → json.load(sys.stdin)) got empty input.
    """

    def test_try_cli_checks_return_code(self):
        """try_cli must check returncode — must not return True on failure."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "result.returncode" in content, \
            "try_cli must check subprocess return code. Without this, " \
            "a stale/broken CLI binary silently causes fail-open."

    def test_try_cli_accepts_empty_stdout_success_as_implicit_allow(self, tmp_path, capsys):
        """Empty stdout with exit 0 is a valid hook allow response."""
        fake_autorun = write_fake_cli(tmp_path)

        hook_entry = load_hook_entry_module()

        with pytest.raises(SystemExit) as exc:
            hook_entry.try_cli(fake_autorun, "{}")

        captured = capsys.readouterr()
        assert exc.value.code == 0
        assert captured.out == ""
        assert captured.err == ""

    def test_try_cli_suppresses_child_stderr_on_success(self, tmp_path, capsys):
        """Successful hooks must not leak dependency warnings to harness stderr."""
        fake_autorun = write_fake_cli(
            tmp_path, stdout='{"continue": true}', stderr="uv warning"
        )

        hook_entry = load_hook_entry_module()

        with pytest.raises(SystemExit) as exc:
            hook_entry.try_cli(fake_autorun, "{}", cli_type="codex")

        captured = capsys.readouterr()
        assert exc.value.code == 0
        assert json.loads(captured.out) == {"continue": True}
        assert captured.err == ""

    def test_try_cli_rejects_non_json_success_without_protocol_noise(self, tmp_path, capsys):
        """Invalid child stdout must trigger fallback without reaching the harness."""
        fake_autorun = write_fake_cli(tmp_path, stdout="not hook json")

        hook_entry = load_hook_entry_module()

        assert hook_entry.try_cli(fake_autorun, "{}", cli_type="claude") is False
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_try_cli_forwards_stderr_only_for_exit_two(self, tmp_path, capsys):
        """Claude's exit-2 block path must retain its denial feedback."""
        fake_autorun = write_fake_cli(
            tmp_path,
            stdout='{"decision": "block"}',
            stderr="blocked for safety",
            exit_code=2,
        )

        hook_entry = load_hook_entry_module()

        with pytest.raises(SystemExit) as exc:
            hook_entry.try_cli(fake_autorun, "{}", cli_type="claude")

        captured = capsys.readouterr()
        assert exc.value.code == 2
        assert json.loads(captured.out) == {"decision": "block"}
        assert captured.err == "blocked for safety\n"

    def test_main_logs_cli_output_bounded(self, tmp_path, monkeypatch, capsys):
        """main() ran its own inline copy of try_cli, which wrote the CLI's
        whole stdout and stderr to the debug log; try_cli bounds them."""
        big = "x" * 50_000
        hook_entry = load_hook_entry_module()

        # A subprocess stand-in, not write_fake_cli: a 50,000-character echo
        # exceeds cmd.exe's 8,191-character line, so the Windows stub failed
        # and main() fell through to the in-process fallback instead.
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"systemMessage": big}), big)

        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path / "home"))
        monkeypatch.setattr(hook_entry, "get_autorun_bin", lambda: tmp_path / "autorun")
        monkeypatch.setattr(hook_entry.subprocess, "run", fake_run)
        monkeypatch.setattr(sys, "argv", ["hook_entry.py", "--cli", "codex"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "SessionStart"})))

        with pytest.raises(SystemExit) as exc:
            hook_entry.main()

        assert exc.value.code == 0
        assert json.loads(capsys.readouterr().out) == {"systemMessage": big}
        logged = (tmp_path / "home" / "hook_entry_debug.log").read_text(encoding="utf-8")
        assert len(logged) < 4 * hook_entry.DEBUG_VALUE_MAX_CHARS, len(logged)

    def test_main_names_the_same_launching_process_on_the_cli_path(self, tmp_path, monkeypatch):
        """_pid is the process that launched the hook, on every hook_entry path.

        The daemon fast path sent os.getppid(); the CLI path sent nothing, so
        the client substituted its own psutil walk and one session's hooks
        could reach the daemon under two different process identities.
        """
        hook_entry = load_hook_entry_module()
        sent = []

        def fake_run(cmd, **kwargs):
            sent.append(json.loads(kwargs["input"]))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setenv("AUTORUN_HOME", str(tmp_path / "home"))
        monkeypatch.setattr(hook_entry, "get_autorun_bin", lambda: tmp_path / "autorun")
        monkeypatch.setattr(hook_entry.subprocess, "run", fake_run)
        monkeypatch.setattr(sys, "argv", ["hook_entry.py", "--cli", "codex"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "SessionStart"})))

        with pytest.raises(SystemExit):
            hook_entry.main()

        assert sent and sent[0]["_pid"] == os.getppid()

    def test_main_does_not_fallback_when_cli_allows_with_empty_stdout(self, tmp_path):
        """Empty successful CLI output must not trigger fallback source lookup."""
        write_fake_cli(tmp_path)

        extension_root = tmp_path / "gemini-extension-no-src"
        extension_root.mkdir()

        env = os.environ.copy()
        env["PATH"] = str(tmp_path)
        env["AUTORUN_PLUGIN_ROOT"] = str(extension_root)
        env.pop("CLAUDE_PLUGIN_ROOT", None)

        result = subprocess.run(
            [_isolated_interpreter(tmp_path), str(HOOK_ENTRY)],
            input=json.dumps({
                "hook_event_name": "BeforeTool",
                "tool_name": "bash_command",
                "tool_input": {"command": "cargo build 2>&1 | head -50"},
            }),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )

        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_tool_gate_fails_closed_when_cli_fails_and_extension_has_no_source(self, tmp_path):
        """A broken CLI fast path must not fail open for Gemini tool gates."""
        write_fake_cli(tmp_path, exit_code=1)

        extension_root = tmp_path / "gemini-extension-no-src"
        extension_root.mkdir()

        env = os.environ.copy()
        env["PATH"] = str(tmp_path)
        env["AUTORUN_PLUGIN_ROOT"] = str(extension_root)
        env.pop("CLAUDE_PLUGIN_ROOT", None)

        result = subprocess.run(
            [_isolated_interpreter(tmp_path), str(HOOK_ENTRY), "--cli", "gemini"],
            input=json.dumps({
                "hook_event_name": "BeforeTool",
                "tool_name": "bash_command",
                "tool_input": {"command": "rm test"},
            }),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )

        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output.get("decision") == "deny"
        assert output.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
        assert "Cannot locate plugin source" in output.get("reason", "")

    @pytest.mark.parametrize(
        ("cli_type", "expected"),
        [
            ("claude", {"continue": True}),
            ("gemini", {"continue": True}),
            ("qwen", {"continue": True}),
            ("codex", {}),
            ("antigravity", {}),
        ],
    )
    def test_missing_source_lifecycle_uses_native_noop(
        self, monkeypatch, capsys, cli_type, expected
    ):
        """The no-source branch follows each lifecycle response protocol."""
        hook_entry = load_hook_entry_module()
        monkeypatch.setattr(hook_entry, "get_plugin_root", lambda: None)
        monkeypatch.setattr(hook_entry, "get_src_dir", lambda: None)
        monkeypatch.setattr(sys, "argv", ["hook_entry.py", "--cli", cli_type])
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"hook_event_name": "SessionStart"})),
        )

        with pytest.raises(SystemExit) as exc:
            hook_entry.run_fallback()

        assert exc.value.code == 0
        response = json.loads(capsys.readouterr().out)
        if cli_type == "claude":
            assert response["continue"] is True
        else:
            assert _without_failure_message(response, expected) == expected

    def test_missing_client_never_replays_a_gate_through_direct_state_dispatch(self, tmp_path):
        plugin = tmp_path / "partial-plugin"
        package = plugin / "src" / "autorun"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        marker = tmp_path / "direct-state-dispatch"
        (package / "__main__.py").write_text(
            f"def main(argv=None):\n    open({str(marker)!r}, 'w').write('state was consulted')\n    return 0\n", encoding="utf-8")
        runner = (
            "import importlib.util,io,json,sys; "
            f"spec=importlib.util.spec_from_file_location('hook',{str(HOOK_ENTRY)!r}); "
            "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
            "sys.argv=['hook_entry.py','--cli','antigravity']; "
            "sys.stdin=io.StringIO(json.dumps({'hook_event_name':'PreToolUse','tool_name':'run_command','tool_input':{'command':'rm -rf victim'}})); "
            "module.run_fallback()"
        )
        env = {**os.environ, "AUTORUN_PLUGIN_ROOT": str(plugin), "AUTORUN_NO_BOOTSTRAP": "1",
               "AUTORUN_HOME": str(tmp_path / "autorun-home")}
        result = subprocess.run([_isolated_interpreter(tmp_path), "-c", runner], env=env,
                                capture_output=True, text=True, timeout=10, cwd=tmp_path)
        assert not marker.exists(), "a failed local guard owner consulted session state"
        assert result.returncode == 0 and result.stderr == "", result.stderr
        assert json.loads(result.stdout)["decision"] == "deny"

    @pytest.mark.parametrize("failure", ["ImportError", "RuntimeError"])
    def test_antigravity_fallback_failure_uses_root_deny_schema(
        self, tmp_path, failure
    ):
        """Exercise run_fallback's real exception branches in a fresh process."""
        plugin = tmp_path / "broken-plugin"
        package = plugin / "src" / "autorun"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "client.py").write_text(
            f"raise {failure}('injected fallback failure')\n",
            encoding="utf-8",
        )
        runner = (
            "import importlib.util, io, json, sys; "
            f"spec=importlib.util.spec_from_file_location('hook', {str(HOOK_ENTRY)!r}); "
            "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
            "sys.argv=['hook_entry.py','--cli','antigravity']; "
            "sys.stdin=io.StringIO(json.dumps({'hook_event_name':'PreToolUse','tool_name':'run_command'})); "
            "module.run_fallback()"
        )
        env = os.environ.copy()
        env.update(
            {
                "AUTORUN_PLUGIN_ROOT": str(plugin),
                "AUTORUN_NO_BOOTSTRAP": "1",
                "AUTORUN_HOME": str(tmp_path / "autorun-home"),
            }
        )

        result = subprocess.run(
            [_isolated_interpreter(tmp_path), "-c", runner],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            cwd=tmp_path,
        )

        assert result.returncode == 0, result.stderr
        response = json.loads(result.stdout)
        assert set(response) == {"decision", "reason"}
        assert response["decision"] == "deny"
        assert "injected fallback failure" in response["reason"]
        assert not {
            "continue", "stopReason", "suppressOutput", "systemMessage"
        } & response.keys()

    def test_antigravity_session_start_fallback_failure_uses_inject_steps(self, tmp_path):
        """A SessionStart bootstrap failure uses Antigravity's native notice field."""
        plugin = tmp_path / "broken-plugin"
        package = plugin / "src" / "autorun"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "__main__.py").write_text(
            "raise RuntimeError('injected lifecycle failure')\n", encoding="utf-8"
        )
        runner = (
            "import importlib.util, io, json, sys; "
            f"spec=importlib.util.spec_from_file_location('hook', {str(HOOK_ENTRY)!r}); "
            "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
            "sys.argv=['hook_entry.py','--cli','antigravity']; "
            "sys.stdin=io.StringIO(json.dumps({'hook_event_name':'SessionStart'})); "
            "module.run_fallback()"
        )
        env = os.environ.copy()
        env.update(
            {
                "AUTORUN_PLUGIN_ROOT": str(plugin),
                "AUTORUN_NO_BOOTSTRAP": "1",
                "AUTORUN_HOME": str(tmp_path / "autorun-home"),
            }
        )

        result = subprocess.run(
            [_isolated_interpreter(tmp_path), "-c", runner],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            cwd=tmp_path,
        )

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {
            "injectSteps": [{
                "ephemeralMessage": "[autorun] Runtime error: injected lifecycle failure"
            }]
        }
        assert result.stderr == ""

    def test_stdin_read_once_in_main(self):
        """stdin must be read once in main(), not inside try_cli."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        main_idx = content.find("def main()")
        main_body = content[main_idx:]
        # stdin should be read in main, not try_cli
        assert "sys.stdin.read()" in main_body or "stdin.read()" in main_body, \
            "main() must read stdin once to preserve it for fallback path"

    def test_stdin_restored_for_fallback(self):
        """After try_cli fails, stdin must be restored for run_fallback."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "io.StringIO" in content, \
            "main() must use io.StringIO to restore stdin for fallback path. " \
            "Without this, run_client() gets empty stdin after try_cli consumes it."

    def test_try_cli_accepts_stdin_data_param(self):
        """try_cli must accept stdin_data parameter (not read stdin itself)."""
        content = HOOK_ENTRY.read_text(encoding="utf-8")
        assert "def try_cli(bin_path" in content
        try_cli_idx = content.find("def try_cli(")
        sig_end = content.find(")", try_cli_idx) + 1
        signature = content[try_cli_idx:sig_end]
        assert "stdin_data" in signature, \
            "try_cli must accept stdin_data as parameter, not read stdin itself"

    def test_fallback_forces_direct_mode(self, monkeypatch):
        """Fallback must not recursively call the daemon after the CLI path fails."""
        module = load_hook_entry_module()
        fake_main_module = types.ModuleType("autorun.__main__")

        def fake_main(argv=None):
            assert os.environ["AUTORUN_USE_DAEMON"] == "0"
            return 0

        fake_main_module.main = fake_main
        monkeypatch.setitem(sys.modules, "autorun.__main__", fake_main_module)
        monkeypatch.setattr(module, "get_plugin_root", lambda: str(PLUGIN_ROOT))
        monkeypatch.delenv("AUTORUN_USE_DAEMON", raising=False)

        with pytest.raises(SystemExit) as exc:
            module.run_fallback()

        assert exc.value.code == 0

    def test_fallback_never_hands_main_the_no_bootstrap_flag(self, monkeypatch):
        """`--no-bootstrap` on hook_entry.py means "do not install
        dependencies"; on `autorun` it means "edit hooks.json to add that flag".
        A hook that reached the fallback with it rewrote hooks.json and printed
        "Bootstrap disabled" instead of answering the hook."""
        module = load_hook_entry_module()
        fake_main_module = types.ModuleType("autorun.__main__")
        received = []

        def fake_main(argv=None):
            received.append(argv)
            return 0

        fake_main_module.main = fake_main
        monkeypatch.setitem(sys.modules, "autorun.__main__", fake_main_module)
        monkeypatch.setattr(module, "get_plugin_root", lambda: str(PLUGIN_ROOT))
        monkeypatch.setattr(sys, "argv", ["hook_entry.py", "--cli", "gemini", "--no-bootstrap"])

        with pytest.raises(SystemExit):
            module.run_fallback()

        assert received == [["--cli", "gemini"]]

    def test_main_does_not_run_fallback_after_cli_timeout_for_prompt(self, tmp_path, monkeypatch, capsys):
        """Prompt hooks must fail open promptly after CLI timeout without fallback."""
        module = load_hook_entry_module()
        fake_autorun = write_fake_cli(tmp_path, sleep_seconds=99)

        def timeout_run(*args, **kwargs):
            raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 0))

        def forbidden_fallback():
            pytest.fail("run_fallback() must not run after CLI timeout")

        monkeypatch.setattr(module, "get_autorun_bin", lambda: fake_autorun)
        monkeypatch.setattr(module.subprocess, "run", timeout_run)
        monkeypatch.setattr(module, "run_fallback", forbidden_fallback)
        monkeypatch.setattr(module.sys, "argv", ["hook_entry.py", "--cli", "claude"])
        monkeypatch.setattr(
            module.sys,
            "stdin",
            io.StringIO(json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "hello"})),
        )

        with pytest.raises(SystemExit) as exc:
            module.main()

        captured = capsys.readouterr()
        assert exc.value.code == 0
        output = json.loads(captured.out)
        assert output["continue"] is True
        assert "timed out" in output.get("systemMessage", "")
        assert captured.err == ""

    def test_main_fails_closed_after_cli_timeout_for_tool_gate(self, tmp_path, monkeypatch, capsys):
        """Permission gates must fail closed promptly after CLI timeout without fallback."""
        module = load_hook_entry_module()
        fake_autorun = write_fake_cli(tmp_path, sleep_seconds=99)

        def timeout_run(*args, **kwargs):
            raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 0))

        def forbidden_fallback():
            pytest.fail("run_fallback() must not run after CLI timeout")

        monkeypatch.setattr(module, "get_autorun_bin", lambda: fake_autorun)
        monkeypatch.setattr(module.subprocess, "run", timeout_run)
        monkeypatch.setattr(module, "run_fallback", forbidden_fallback)
        monkeypatch.setattr(module.sys, "argv", ["hook_entry.py", "--cli", "claude"])
        monkeypatch.setattr(
            module.sys,
            "stdin",
            io.StringIO(json.dumps({
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "echo ok"},
            })),
        )

        with pytest.raises(SystemExit) as exc:
            module.main()

        captured = capsys.readouterr()
        assert exc.value.code == 0
        output = json.loads(captured.out)
        assert output.get("hookSpecificOutput", {}).get("permissionDecision") == "allow"
        assert "degraded_decision" in captured.out
        assert captured.err == ""

    def test_the_pipe_to_the_cli_child_is_utf8_both_ways(self, monkeypatch, capsys):
        """try_cli hands the payload to its child with text=True, which encodes
        with the locale (cp1252 on Windows): `ā` raised UnicodeEncodeError
        before the child ran. The child here is a real Python process that
        echoes what it read, so the real kwargs and env carry the bytes."""
        hook_entry = load_hook_entry_module()
        echo = (
            "import json,sys; text=sys.stdin.read(); "
            "print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny', "
            "'permissionDecisionReason': text}}, ensure_ascii=False))"
        )
        real_run = subprocess.run

        def run_echo(_cmd, **kwargs):
            return real_run([sys.executable, "-c", echo], **kwargs)

        monkeypatch.setattr(hook_entry.subprocess, "run", run_echo)
        monkeypatch.setenv("PYTHONIOENCODING", "cp1252")  # what the child would inherit

        with pytest.raises(SystemExit):
            hook_entry.try_cli(Path(sys.executable), "rm /tmp/ā-の-с", "codex", "PreToolUse")

        assert "ā-の-с" in capsys.readouterr().out

    @pytest.mark.parametrize("decoder", ["cp1252", "utf-8"])
    def test_hook_reads_utf8_stdin_whatever_the_locale_decoder(self, ensure_single_daemon, decoder):
        """Harnesses write UTF-8. Windows' CPython decodes piped stdin with the
        ANSI code page, where bytes such as 0x81 (in `ā`, `の`, `с`) have no
        mapping: the hook died with a traceback and exit 1, which harnesses
        treat as a non-blocking error, so the guarded command ran. Forced
        here with PYTHONIOENCODING so the Windows behaviour runs on any OS.
        """
        env = os.environ.copy()
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["PYTHONIOENCODING"] = decoder
        payload = json.dumps({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "rm /tmp/ā-の-с"},
        }, ensure_ascii=False).encode("utf-8")

        result = subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input=payload, capture_output=True, env=env, timeout=10,
        )

        stderr = result.stderr.decode("utf-8", "replace")
        assert "Traceback" not in stderr, stderr
        assert result.returncode == 2, (result.returncode, stderr)
        output = json.loads(result.stdout)
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "ā-の-с" in output["hookSpecificOutput"]["permissionDecisionReason"]

    def test_hook_rm_blocked_no_stderr(self, ensure_single_daemon):
        """Full e2e: hook_entry.py blocks rm with exit code 2.

        Claude Code Bug #4669 Workaround:
        Blocked commands now exit with code 2 and write reason to stderr.
        This is the only way to ACTUALLY block tools in Claude Code.
        Exit code 2 + stderr message is shown to Claude, allowing it to
        understand why the command was blocked and try alternatives.

        Takes `ensure_single_daemon` so a daemon is already listening. Without
        it this spawns the hook cold, and under full-suite CPU contention the
        daemon's own start-up exceeded the 5s wrapper budget: the hook then
        denied for the right *shape* (exit 2) with the wrong reason, "autorun
        CLI timed out after 5s" instead of the rm guard, and the reason
        assertion below failed. That is a cold-start race in the test, not a
        defect in the guard — the wrapper timeout is a contract with the
        harness and must not be widened to paper over it.
        """
        env = os.environ.copy()
        env['CLAUDE_PLUGIN_ROOT'] = str(PLUGIN_ROOT)
        payload = json.dumps({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "rm /tmp/test"}
        })

        result = subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input=payload,
            capture_output=True,
            text=True,
            env=env,
            timeout=10
        )

        # Blocked commands MUST exit with code 2 (Claude Code bug #4669 workaround)
        # Exit code 2 = blocking error, Claude Code shows stderr to user
        assert result.returncode == 2, \
            f"Blocked rm should exit with code 2, got: {result.returncode}"

        # Must have valid JSON on stdout
        try:
            output = json.loads(result.stdout)
        except json.JSONDecodeError:
            pytest.fail(
                f"No valid JSON on stdout (this causes Claude Code fail-open).\n"
                f"stdout: {result.stdout[:200]}\n"
                f"stderr: {result.stderr[:200]}"
            )

        # Must deny rm
        # continue=True: AI keeps running. Tool blocked by permissionDecision + exit code 2 (Bug #4669)
        assert output.get("continue") is True, \
            f"PreToolUse must have continue=True (AI keeps running). Got: {output}"
        perm_decision = output.get("hookSpecificOutput", {}).get("permissionDecision", output.get("decision"))
        assert perm_decision == "deny", \
            f"rm should get permissionDecision=deny but got: {perm_decision}"

        # stderr SHOULD contain the denial reason (exit code 2 shows stderr to Claude)
        # This is the workaround for bug #4669 - stderr is shown, stdout JSON ignored
        assert result.stderr, \
            "Blocked command should have stderr message for exit code 2. stderr was empty."
        assert "trash" in result.stderr.lower() or "blocked" in result.stderr.lower(), \
            f"stderr should contain helpful message. Got: {result.stderr[:200]}"


# =============================================================================
# Test: hooks.json (Claude Code default path) Configuration
# =============================================================================


class TestHooksJson:
    """Verify plugins/autorun/hooks/hooks.json is correctly configured for Claude Code."""

    def test_uses_hook_entry(self):
        """claude-hooks.json calls hook_entry.py."""
        hooks_json = PLUGIN_ROOT / "hooks" / "hooks.json"
        content = hooks_json.read_text(encoding="utf-8")
        assert "hook_entry.py" in content

    def test_no_direct_cli_reference(self):
        """claude-hooks.json uses hook_entry.py, not direct CLI."""
        hooks_json = PLUGIN_ROOT / "hooks" / "hooks.json"
        data = json.loads(hooks_json.read_text(encoding="utf-8"))

        for event, matchers in data.get("hooks", {}).items():
            for matcher in matchers:
                for hook in matcher.get("hooks", []):
                    command = hook.get("command", "")
                    # Should use hook_entry.py wrapper
                    if "autorun" in command.lower():
                        assert "hook_entry.py" in command

    def test_each_installed_command_carries_its_event_and_is_valid_shell(self):
        from autorun.platforms import posix_shell

        shell = posix_shell()
        hooks_json = PLUGIN_ROOT / "hooks" / "hooks.json"
        data = json.loads(hooks_json.read_text(encoding="utf-8"))

        commands = [
            (event, hook["command"])
            for event, matchers in data["hooks"].items()
            for matcher in matchers
            for hook in matcher["hooks"]
        ]
        for event, command in commands:
            assert command.count(f"--event {event}") == 2, (event, command)
        assert shell is not None, "A usable POSIX shell (Git Bash on Windows) is required"
        for event, command in commands:
            checked = subprocess.run(
                [shell, "-n", "-c", command], capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            assert checked.returncode == 0, (event, checked.stdout, checked.stderr)

    def test_no_shell_script_reference(self):
        """claude-hooks.json does not reference old shell script."""
        hooks_json = PLUGIN_ROOT / "hooks" / "hooks.json"
        content = hooks_json.read_text(encoding="utf-8")
        assert "autorun-hook.sh" not in content


# =============================================================================
# Test: daemon startup owns no package-manager side effects
# =============================================================================


def test_daemon_startup_never_installs_packages_in_the_background():
    content = DAEMON_PY.read_text(encoding="utf-8")

    assert "subprocess" not in content
    assert "pip install" not in content
    assert "threading.Thread" not in content
    assert "Reinstall autorun before daemon startup" in content


# =============================================================================
# Test: UV Compatibility (catches pyproject.toml / UV version mismatches)
# =============================================================================


class TestUVCompatibility:
    """Verify pyproject.toml works with installed UV without warnings.

    Root cause this catches: UV versions may deprecate/remove [tool.uv] fields
    (e.g., `default-extras` was removed in UV 0.9+). When UV encounters unknown
    fields, it prints warnings to stderr. Claude Code interprets any hook stderr
    as "hook error", causing ALL hooks to fail silently — the hook returns valid
    JSON but Claude reports "PreToolUse:Bash hook error" and ignores it.

    This class of bug is invisible: hooks appear to "work" (no crash) but provide
    no protection (all blocked commands pass through).
    """

    def test_uv_available(self):
        """UV must be installed for hook execution."""
        import shutil
        uv_path = shutil.which("uv")
        assert uv_path is not None, (
            "UV not found in PATH. Hooks require UV for execution. "
            "Install: curl -LsSf https://astral.sh/uv/install.sh | sh"
        )

    def test_uv_run_no_stderr_warnings(self):
        """uv run --project <plugin_root> must produce no stderr.

        Claude Code hooks run via 'uv run --project ${CLAUDE_PLUGIN_ROOT} python ...'.
        Any stderr output causes Claude Code to report 'hook error' and ignore
        the hook's JSON response, effectively disabling all hook protections.

        Common causes of stderr:
        - Deprecated [tool.uv] fields (e.g., default-extras removed in UV 0.9+)
        - Invalid pyproject.toml syntax
        - Missing dependencies during resolution
        """
        result = subprocess.run(
            ["uv", "run", "--project", str(PLUGIN_ROOT), "python", "-c", "print('ok')"],
            capture_output=True,
            text=True,
            timeout=30,
        )

        # Filter out expected UV output (build/install messages go to stderr)
        stderr_lines = [
            line for line in result.stderr.strip().splitlines()
            if line.strip()
            and not line.strip().startswith("Building ")
            and not line.strip().startswith("Built ")
            and not line.strip().startswith("Installed ")
            and not line.strip().startswith("Uninstalled ")
            and not line.strip().startswith("Resolved ")
            and not line.strip().startswith("Prepared ")
            and not line.strip().startswith("Audited ")
        ]

        assert len(stderr_lines) == 0, (
            f"UV produced unexpected stderr (causes Claude Code 'hook error'):\n"
            f"{''.join(stderr_lines)}\n\n"
            f"Fix: Check [tool.uv] section in {PLUGIN_ROOT}/pyproject.toml for "
            f"deprecated fields. Run 'uv run --project {PLUGIN_ROOT} python -c pass' "
            f"to reproduce."
        )
        assert result.returncode == 0, (
            f"uv run failed with exit code {result.returncode}.\n"
            f"stderr: {result.stderr}\n"
            f"Fix: Run 'uv run --project {PLUGIN_ROOT} python -c pass' to diagnose."
        )

    def test_pyproject_toml_no_deprecated_uv_fields(self):
        """pyproject.toml [tool.uv] must not contain deprecated fields.

        UV has removed fields across versions:
        - default-extras: removed in UV 0.9+ (use main dependencies instead)

        When deprecated fields are present, UV prints warnings to stderr,
        which Claude Code interprets as hook errors.
        """
        try:
            import tomllib
        except ImportError:
            import tomli as tomllib  # type: ignore[no-redef]

        pyproject_path = PLUGIN_ROOT / "pyproject.toml"
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)

        uv_config = data.get("tool", {}).get("uv", {})

        # Known deprecated fields
        deprecated_fields = {
            "default-extras": "Removed in UV 0.9+. Move extras to main [project] dependencies instead.",
        }

        found_deprecated = []
        for field, fix in deprecated_fields.items():
            if field in uv_config:
                found_deprecated.append(f"  - {field}: {fix}")

        assert len(found_deprecated) == 0, (
            "pyproject.toml [tool.uv] contains deprecated fields that cause UV stderr warnings.\n"
            "Claude Code treats hook stderr as errors, disabling all hook protections.\n\n"
            "Deprecated fields found:\n" + "\n".join(found_deprecated) + "\n\n"
            f"File: {pyproject_path}"
        )

    def test_hook_entry_via_uv_no_stderr(self):
        """hook_entry.py invoked via UV must produce no stderr.

        This is the actual command Claude Code runs. Tests the full chain:
        UV project resolution → Python launch → hook_entry.py → JSON output.

        Any stderr output = Claude Code reports 'hook error' = hooks disabled.
        """
        env = os.environ.copy()
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)

        result = subprocess.run(
            [
                "uv", "run", "--project", str(PLUGIN_ROOT),
                "python", str(HOOK_ENTRY),
            ],
            capture_output=True,
            text=True,
            input='{"tool_name":"Bash","tool_input":{"command":"echo test"}}',
            env=env,
            timeout=15,
        )

        assert result.returncode == 0, (
            f"Hook exited with code {result.returncode}.\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )

        # Phase 1B: empty stdout = pass-through = implicit allow (no rules fired).
        # Input {"tool_name":"Bash",...} with no hook_event_name → event=unknown →
        # dispatch returns None → exit 0 with no stdout (RTK compatibility).
        output = json.loads(result.stdout) if result.stdout.strip() else {}

        # Check for unexpected stderr (filter build/install noise)
        stderr_lines = [
            line for line in result.stderr.strip().splitlines()
            if line.strip()
            and not line.strip().startswith("Building ")
            and not line.strip().startswith("Built ")
            and not line.strip().startswith("Installed ")
            and not line.strip().startswith("Uninstalled ")
            and not line.strip().startswith("Resolved ")
            and not line.strip().startswith("Prepared ")
            and not line.strip().startswith("Audited ")
        ]

        assert len(stderr_lines) == 0, (
            f"Hook produced unexpected stderr (Claude Code treats as 'hook error'):\n"
            f"{''.join(stderr_lines)}\n\n"
            f"JSON output was valid: {output}\n"
            f"Fix: Check pyproject.toml [tool.uv] for deprecated fields, or "
            f"check hook_entry.py for stderr output."
        )

    def test_hook_entry_rm_blocked_or_warned(self):
        """Hook should handle 'rm' commands (block, warn, or pass through cleanly).

        Regardless of whether rm is blocked or allowed, the hook must:
        1. Return valid JSON
        2. Exit 0
        3. Produce no stderr warnings
        """
        env = os.environ.copy()
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)

        result = subprocess.run(
            [
                "uv", "run", "--project", str(PLUGIN_ROOT),
                "python", str(HOOK_ENTRY),
            ],
            capture_output=True,
            text=True,
            input='{"tool_name":"Bash","tool_input":{"command":"rm /tmp/nonexistent_file_xyz"}}',
            env=env,
            timeout=15,
        )

        assert result.returncode == 0, (
            f"Hook crashed on 'rm' command (exit {result.returncode}).\n"
            f"stderr: {result.stderr}"
        )

        # Phase 1B: empty stdout = pass-through = implicit allow.
        # Input has no hook_event_name → event=unknown → dispatch returns None →
        # exit 0 with no stdout. Empty = pass-through (no rules fire without event).
        output = json.loads(result.stdout) if result.stdout.strip() else {}

        # Empty dict = pass-through = implicit allow (not a block)
        assert output.get("continue", True) is not False, (
            f"Hook should not block 'rm' without configured session rules: {output}"
        )


# =============================================================================
# Test: Cache Sync (source vs installed plugin)
# =============================================================================


def cache_version_dirs(cache_root: Path) -> list[Path]:
    """Every installed version under a Claude ``ar`` cache root, either layout.

    The installer writes two layouts on purpose (``installer/claude.py:from_checkout``):
    a checkout install copies the whole plugin directory, ``pyproject.toml``
    included; the installed ``autorun`` command (the PyPI route) copies the
    built package, which has no project file, and its hooks run the cache's
    own ``.venv`` interpreter. ``runtime.hook_command`` and
    ``runtime.probe_hook_runtime`` choose between them by that file, so a
    wheel cache must never be given one. Both layouts carry the manifest.
    """
    if not cache_root.is_dir():
        return []
    return sorted(
        d for d in cache_root.iterdir()
        if d.is_dir() and (d / ".claude-plugin" / "plugin.json").is_file()
    )


def deprecated_uv_fields_in_cache(version_dirs: list[Path]) -> list[str]:
    """Deprecated ``[tool.uv]`` fields in checkout-layout caches.

    A wheel-layout cache has no ``pyproject.toml``, so uv never reads one
    there and there is nothing to go stale.
    """
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib  # type: ignore[no-redef]

    deprecated_fields = {"default-extras"}
    errors = []
    for version_dir in version_dirs:
        pyproject_path = version_dir / "pyproject.toml"
        if not pyproject_path.is_file():
            continue
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
        found = deprecated_fields & set(data.get("tool", {}).get("uv", {}).keys())
        if found:
            errors.append(f"  {pyproject_path}: deprecated fields {sorted(found)}")
    return errors


class TestCacheVersionDiscovery:
    """Both cache layouts count as installed; only a checkout cache is parsed."""

    def _version(self, root: Path, name: str, *, pyproject: str | None) -> Path:
        d = root / name
        (d / ".claude-plugin").mkdir(parents=True)
        (d / ".claude-plugin" / "plugin.json").write_text('{"name": "ar"}', encoding="utf-8")
        if pyproject is not None:
            (d / "pyproject.toml").write_text(pyproject, encoding="utf-8")
        return d

    def test_wheel_layout_cache_is_found_and_has_nothing_to_check(self, tmp_path):
        wheel = self._version(tmp_path, "1.0.0rc5", pyproject=None)
        assert cache_version_dirs(tmp_path) == [wheel]
        assert deprecated_uv_fields_in_cache([wheel]) == []

    def test_checkout_layout_cache_is_checked(self, tmp_path):
        stale = self._version(
            tmp_path, "1.0.0rc5", pyproject='[tool.uv]\ndefault-extras = ["pdf"]\n'
        )
        assert cache_version_dirs(tmp_path) == [stale]
        assert deprecated_uv_fields_in_cache([stale]) == [
            f"  {stale / 'pyproject.toml'}: deprecated fields ['default-extras']"
        ]

    def test_directory_without_manifest_is_not_a_version(self, tmp_path):
        (tmp_path / "leftover").mkdir()
        (tmp_path / ".autorun-install.lock").write_text("", encoding="utf-8")
        assert cache_version_dirs(tmp_path) == []
        assert cache_version_dirs(tmp_path / "missing") == []


class TestCacheSync:
    """Verify a checkout-layout cache's pyproject.toml has no deprecated fields.

    When the plugin cache has a stale pyproject.toml with deprecated fields,
    hooks fail even though the source is fixed. This test catches the case
    where a developer fixes the source but forgets to update the cache.
    """

    @pytest.mark.e2e
    @pytest.mark.skipif(not live_install_checks_enabled(), reason=LIVE_INSTALL_CHECKS_SKIP)
    def test_cache_pyproject_no_deprecated_uv_fields(self):
        """Cached pyproject.toml must not have deprecated [tool.uv] fields.

        The plugin cache at ~/.claude/plugins/cache/ is what Claude Code
        actually loads at runtime. Even if the source is fixed, a stale
        cache causes hook errors.
        """
        cache_root = real_home() / ".claude" / "plugins" / "cache" / "autorun" / "ar"
        versions = cache_version_dirs(cache_root)
        if not versions:
            live_install_missing(
                "The Claude plugin cache",
                "uv run --project plugins/autorun python -m autorun --install ar --force --claude",
            )

        errors = deprecated_uv_fields_in_cache(versions)
        assert not errors, (
            "Plugin cache has deprecated [tool.uv] fields that cause hook errors:\n"
            + "\n".join(errors) + "\n\n"
            f"Source: {PLUGIN_ROOT / 'pyproject.toml'}\n"
            "Run: uv run --project plugins/autorun python -m autorun --install ar --force --claude"
        )


# =============================================================================
# Test: Old Files Removed
# =============================================================================


def _check_block_hook(session_id, cmd):
    """Daemon-path helper replacing deleted should_block_command.
    Returns the full hook response dict if blocked (deny), else None.
    """
    if not cmd or not cmd.strip():
        return None
    src_dir = PLUGIN_ROOT / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    from autorun.core import EventContext, ThreadSafeDB
    from autorun import plugins as _plugins
    ctx = EventContext(
        session_id=session_id, event="PreToolUse", tool_name="Bash",
        tool_input={"command": cmd}, store=ThreadSafeDB(),
    )
    result = _plugins.check_blocked_commands(ctx)
    if result is None:
        return None
    perm = result.get("hookSpecificOutput", {}).get("permissionDecision", "allow")
    return result if perm == "deny" else None


class TestCommandBlockingE2E:
    """End-to-end tests for command blocking through the hook system.

    Tests exercise check_blocked_commands() (daemon path) to verify that
    dangerous commands are blocked with permissionDecision="deny" + continue=True,
    and safe commands are allowed.

    Bug history:
    - UV stderr from deprecated pyproject.toml fields caused Claude Code to
      treat hook output as "hook error" → fail-open → ALL commands passed
    - Substring matching caused "/ar:plannew" to match "rm" pattern (substring
      of "plannew") → false positive blocking of slash commands
    """

    # ─── Dangerous commands MUST be blocked ───────────────────────────

    def test_rm_is_blocked(self):
        """rm /tmp/file MUST be blocked by default integrations."""
        result = _check_block_hook("test-session", "rm /tmp/file")
        assert result is not None, \
            "rm should be blocked but was allowed. Check DEFAULT_INTEGRATIONS in config.py"
        # For Claude Code deny, 'reason' and 'systemMessage' are intentionally empty
        # (message goes to stderr via exit 2, anti-triple-print).
        # The canonical location is hookSpecificOutput.permissionDecisionReason.
        reason = result.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
        assert "trash" in reason.lower(), f"reason should mention trash: {reason}"

    def test_rm_rf_is_blocked(self):
        """rm -rf /tmp/dir MUST be blocked."""
        result = _check_block_hook("test-session", "rm -rf /tmp/dir")
        assert result is not None, \
            "rm -rf should be blocked. Check DEFAULT_INTEGRATIONS in config.py"

    def test_sudo_rm_is_blocked(self):
        """sudo rm /tmp/file MUST be blocked (prefix detection)."""
        result = _check_block_hook("test-session", "sudo rm /tmp/file")
        assert result is not None, \
            "sudo rm should be blocked via command prefix detection"

    def test_git_reset_hard_matches_pattern(self):
        """'git reset --hard' pattern MUST match the command."""
        from autorun.command_detection import command_matches_pattern
        assert command_matches_pattern(
            "git reset --hard HEAD~1", "git reset --hard"
        ), "git reset --hard should match pattern"

    # ─── Safe commands MUST be allowed ────────────────────────────────

    def test_echo_is_allowed(self):
        """echo is a safe command, must not be blocked."""
        result = _check_block_hook("test-session", "echo hello")
        assert result is None, \
            f"echo should be allowed but was blocked: {result}"

    def test_ls_is_allowed(self):
        """ls is a safe command, must not be blocked."""
        result = _check_block_hook("test-session", "ls -la")
        assert result is None, \
            f"ls should be allowed but was blocked: {result}"

    def test_pwd_is_allowed(self):
        """pwd is a safe command, must not be blocked."""
        result = _check_block_hook("test-session", "pwd")
        assert result is None, \
            f"pwd should be allowed but was blocked: {result}"

    def test_git_status_is_allowed(self):
        """git status is safe, must not be blocked."""
        result = _check_block_hook("test-session", "git status")
        assert result is None, \
            f"git status should be allowed but was blocked: {result}"

    def test_git_log_is_allowed(self):
        """git log is safe, must not be blocked."""
        result = _check_block_hook("test-session", "git log --oneline -5")
        assert result is None, \
            f"git log should be allowed but was blocked: {result}"

    def test_uv_run_is_allowed(self):
        """uv run is safe, must not be blocked."""
        result = _check_block_hook("test-session", "uv run pytest -v")
        assert result is None, \
            f"uv run should be allowed but was blocked: {result}"

    # ─── Response format validation ───────────────────────────────────

    def test_deny_response_has_continue_true(self):
        """deny response MUST have continue=True (AI keeps running, tool blocked by permissionDecision)."""
        from autorun.core import EventContext
        ctx = EventContext(session_id="test-format", event="PreToolUse")
        response = ctx.deny("test")
        assert response["continue"] is True, \
            "deny response must set continue=True (AI keeps running). Tool blocked by permissionDecision + exit 2."
        assert response["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_allow_response_has_continue_true(self):
        """allow response MUST have continue=true to let tool proceed."""
        from autorun.core import EventContext
        ctx = EventContext(session_id="test-format", event="PreToolUse")
        response = ctx.allow("ok")
        assert response["continue"] is True, \
            "allow response must set continue=true"
        assert response["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_deny_response_has_permission_decision(self):
        """deny response MUST have permissionDecision='deny' to block tool."""
        from autorun.core import EventContext
        ctx = EventContext(session_id="test-format", event="PreToolUse")
        response = ctx.deny("blocked rm")
        assert response["hookSpecificOutput"]["permissionDecision"] == "deny", \
            "deny response must have permissionDecision='deny'"
        assert "blocked rm" in response["hookSpecificOutput"]["permissionDecisionReason"]


class TestSlashCommandFalsePositives:
    """Tests that slash commands are NOT falsely blocked by hook patterns.

    Bug history: Substring matching caused "/ar:plannew" to match "rm"
    pattern because "rm" is a substring of "plannew". The AST-based
    command detection (command_detection.py) fixes this by parsing the
    command as a shell AST and only matching commands in command position,
    not as substrings of arguments or other tokens.

    These tests prevent regression of the fix by verifying that all
    autorun slash commands are not falsely blocked.
    """

    # ─── Pattern matching must not match substrings ───────────────────

    def test_rm_pattern_does_not_match_plannew(self):
        """'rm' pattern must NOT match '/ar:plannew' (substring bug)."""
        from autorun.command_detection import command_matches_pattern
        assert not command_matches_pattern("/ar:plannew", "rm"), \
            "'rm' falsely matched '/ar:plannew' — substring matching bug. " \
            "command_matches_pattern must use AST-based detection."

    def test_rm_pattern_does_not_match_autorun(self):
        """'rm' pattern must NOT match '/ar:autorun' (substring 'run')."""
        from autorun.command_detection import command_matches_pattern
        assert not command_matches_pattern("/ar:autorun task", "rm"), \
            "'rm' falsely matched '/ar:autorun' — substring matching bug"

    def test_rm_pattern_does_not_match_planrefine(self):
        """'rm' pattern must NOT match '/ar:planrefine'."""
        from autorun.command_detection import command_matches_pattern
        assert not command_matches_pattern("/ar:planrefine", "rm")

    def test_rm_pattern_does_not_match_commit(self):
        """'rm' pattern must NOT match '/ar:commit'."""
        from autorun.command_detection import command_matches_pattern
        assert not command_matches_pattern("/ar:commit", "rm")

    def test_rm_pattern_does_not_match_echo_rm(self):
        """'rm' pattern must NOT match 'echo rm' (argument position)."""
        from autorun.command_detection import command_matches_pattern
        assert not command_matches_pattern("echo rm", "rm"), \
            "'rm' falsely matched 'echo rm' — rm is an argument, not a command"

    # ─── Slash commands must not be blocked ───────────────────────────

    def test_slash_plannew_not_blocked(self):
        """'/ar:plannew' must not be blocked by any pattern."""
        result = _check_block_hook("test-session", "/ar:plannew")
        assert result is None, \
            f"/ar:plannew was falsely blocked: {result}"

    def test_slash_go_not_blocked(self):
        """'/ar:go task' must not be blocked."""
        result = _check_block_hook("test-session", "/ar:go implement feature")
        assert result is None, \
            f"/ar:go was falsely blocked: {result}"

    def test_slash_status_not_blocked(self):
        """'/ar:st' must not be blocked."""
        result = _check_block_hook("test-session", "/ar:st")
        assert result is None, \
            f"/ar:st was falsely blocked: {result}"

    def test_slash_commit_not_blocked(self):
        """'/ar:commit' must not be blocked."""
        result = _check_block_hook("test-session", "/ar:commit")
        assert result is None, \
            f"/ar:commit was falsely blocked: {result}"

    def test_slash_philosophy_not_blocked(self):
        """'/ar:philosophy' must not be blocked."""
        result = _check_block_hook("test-session", "/ar:philosophy")
        assert result is None, \
            f"/ar:philosophy was falsely blocked: {result}"

    def test_slash_estop_not_blocked(self):
        """'/ar:sos' (emergency stop) must not be blocked."""
        result = _check_block_hook("test-session", "/ar:sos")
        assert result is None, \
            f"/ar:sos was falsely blocked: {result}"

    # ─── Edge cases: rm in various positions ──────────────────────────

    def test_rm_actual_command_IS_blocked(self):
        """Actual 'rm file' command must still be blocked."""
        result = _check_block_hook("test-session", "rm /tmp/test.txt")
        assert result is not None, \
            "Actual 'rm' command should be blocked"

    def test_trash_is_allowed(self):
        """'trash' (the safe alternative) must be allowed."""
        result = _check_block_hook("test-session", "trash /tmp/test.txt")
        assert result is None, \
            f"'trash' should be allowed (it's the safe alternative to rm): {result}"

    def test_echo_rm_is_allowed(self):
        """'echo rm' — rm as argument to echo must be allowed (not blocked as rm)."""
        result = _check_block_hook("test-session", "echo rm")
        assert result is None, \
            f"'echo rm' should be allowed (rm is an echo argument, not a command): {result}"


class TestAllLocationsSync:
    """Verify all code locations stay synchronized across platforms.

    This prevents recurring desync bugs where:
    - Source is fixed but cache/UV tool/Gemini extension have old code
    - UV tool install --force doesn't invalidate cache (uv#9492)
    - Gemini extensions install creates separate copies
    - Build/ artifacts lag behind source

    9 code locations that can desync:
    1. Source: plugins/autorun/src/autorun/
    2. Dev venv: plugins/autorun/.venv/.../autorun/
    3. Build: plugins/autorun/build/lib/autorun/
    4. Claude cache: ~/.claude/plugins/cache/autorun/ar/0.11.0/
    5. UV tool: ~/.local/share/uv/tools/autorun/.../autorun/
    6. Gemini extension: ~/.gemini/extensions/ar/

    Target state (after symlink migration):
    - Source: 1 location (authoritative)
    - Symlinks: UV tool (editable), Gemini extension (link)
    - Caches: Claude Code cache (synced via --install --force)
    - Deleted: Build artifacts (not needed)
    """

    def test_source_hooks_json_is_claude_format(self):
        """Source hooks.json must have Claude Code format (post-split-layout:
        plugins/autorun/hooks/hooks.json holds only Claude events)."""
        hooks_json = PLUGIN_ROOT / "hooks" / "hooks.json"
        content = hooks_json.read_text(encoding="utf-8")

        assert "PreToolUse" in content, \
            "Must have Claude Code event names (not Gemini's BeforeTool)"
        assert "${CLAUDE_PLUGIN_ROOT}" in content, \
            "Must use Claude Code variables (not Gemini's ${extensionPath})"
        assert "run_shell_command" not in content, \
            "Must NOT use Gemini tool names (run_shell_command) in Claude hooks"
        hooks_data = json.loads(content)
        assert set(hooks_data) == {"hooks"}, (
            "Codex plugin loading parses hooks/hooks.json with a strict schema; "
            "metadata such as description belongs in plugin.json"
        )

    @pytest.mark.e2e
    @pytest.mark.skipif(not live_install_checks_enabled(), reason=LIVE_INSTALL_CHECKS_SKIP)
    def test_cache_matches_source_hook_entry(self):
        """Location 4: the current Claude cache must match current source."""
        cache_root = real_home() / ".claude" / "plugins" / "cache" / "autorun" / "ar"
        if not cache_root.is_dir():
            live_install_missing(
                "The Claude plugin cache",
                "uv run --project plugins/autorun python -m autorun --install ar --force --claude",
            )

        manifest = json.loads(
            (PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        cache_file = cache_root / manifest["version"] / "hooks" / "hook_entry.py"
        assert cache_file.is_file(), (
            f"Current Claude cache {cache_file} is missing. "
            "Run: uv run --project plugins/autorun python -m autorun --install ar --force --claude"
        )
        source_content = (PLUGIN_ROOT / "hooks" / "hook_entry.py").read_text(encoding="utf-8")
        assert cache_file.read_text(encoding="utf-8") == source_content, (
            f"Cache {cache_file} doesn't match source. "
            "Run: uv run --project plugins/autorun python -m autorun --install ar --force --claude"
        )

    def test_uv_tool_is_editable_not_copy(self):
        """The generated UV command requests an editable installation."""
        from autorun.installer.runtime import uv_tool_install_argv

        argv = uv_tool_install_argv(PLUGIN_ROOT)
        assert argv[:3] == ("uv", "tool", "install")
        assert "--editable" in argv

    @pytest.mark.e2e
    @pytest.mark.skipif(not live_install_checks_enabled(), reason=LIVE_INSTALL_CHECKS_SKIP)
    def test_gemini_extension_hooks_match_source(self):
        """Installed Gemini hooks must match the generated registered source."""
        gemini_ext = real_home() / ".gemini/extensions/ar"

        if not gemini_ext.exists():
            # The Gemini CLI is retired and installed only with --gemini, so
            # its absence is not a broken install.
            pytest.skip(f"Gemini extension not installed under {real_home()} (autorun --install --gemini)")

        source_hooks = (
            real_home()
            / ".autorun/installer/extension-sources/gemini/ar/hooks/hooks.json"
        )
        ext_hooks = gemini_ext / "hooks" / "hooks.json"

        assert source_hooks.exists(), (
            f"Generated Gemini extension source is missing at {source_hooks}. "
            "Run: uv run --project plugins/autorun python -m autorun "
            "--install ar --gemini --force"
        )
        assert ext_hooks.exists(), (
            f"Gemini extension missing hooks.json at {ext_hooks}. "
            "Run: uv run --project plugins/autorun python -m autorun "
            "--install ar --gemini --force"
        )

        source_content = source_hooks.read_text(encoding="utf-8")
        ext_content = ext_hooks.read_text(encoding="utf-8")
        assert source_content == ext_content, (
            f"Gemini extension hooks.json doesn't match source. "
            f"Source: {source_hooks}\n"
            f"Extension: {ext_hooks}\n"
            f"Run: uv run --project plugins/autorun python -m autorun --install --force"
        )

    def test_build_artifacts_do_not_exist(self):
        """Locations 3, 9: Build artifacts should be deleted."""
        build_dirs = [
            PLUGIN_ROOT / "build",
            real_home() / ".gemini/extensions/ar/build"
        ]

        for build_dir in build_dirs:
            if build_dir.exists() and not build_dir.is_symlink():
                pytest.fail(
                    f"Build artifacts at {build_dir} should not exist (gitignored). "
                    f"These are setuptools artifacts that lag behind source. "
                    f"Run: trash {build_dir}"
                )

    def test_only_one_daemon_process(self, daemon_manager):
        """Verify test-spawned daemons don't accumulate.

        Uses DaemonManager.assert_daemon_count() which:
        - Distinguishes test-spawned from production daemons
        - Kills extras (keeps oldest test daemon)
        - Fails at >2 test daemons, warns at 1-2
        - Never touches production daemons
        """
        daemon_manager.assert_daemon_count(max_test_daemons=2)


class TestCleanup:
    """Verify old/unused files are removed."""

    def test_shell_script_deleted(self):
        """autorun-hook.sh should not exist."""
        old_script = PLUGIN_ROOT / "hooks" / "autorun-hook.sh"
        assert not old_script.exists()


@pytest.mark.parametrize("cli_type", ["claude", "codex", "qwen"])
def test_the_stdlib_fail_closed_permission_request_deny_is_the_registrys(cli_type, capsys):
    """hook_entry.fail_closed_tool_gate sent PermissionRequest the PreToolUse
    deny (and exit 2 on Claude). These harnesses read this event's verdict
    only from hookSpecificOutput.decision, so the deny was dropped whenever
    autorun could not be imported or its CLI timed out."""
    from autorun.platforms import platform_for

    hook_entry = load_hook_entry_module()
    with pytest.raises(SystemExit) as exc:
        hook_entry.fail_closed_tool_gate("daemon unavailable", cli_type, "PermissionRequest")

    captured = capsys.readouterr()
    sent = json.loads(captured.out)
    reason = sent["hookSpecificOutput"]["decision"]["message"]
    assert exc.value.code == 0
    assert captured.err == ""
    assert sent == platform_for(cli_type).hook_protocol.fail_closed_permission_request_response(
        reason, "PermissionRequest"
    )
    assert "daemon unavailable" in reason


@pytest.mark.parametrize("cli_type", ["claude", "codex", "qwen"])
def test_installed_permission_event_survives_bootstrap_failure(monkeypatch, capsys, cli_type):
    hook_entry = load_hook_entry_module()
    monkeypatch.setattr(hook_entry.sys, "argv", ["hook_entry.py", "--cli", cli_type, "--event", "PermissionRequest"])
    monkeypatch.setattr(hook_entry.sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "FutureUnknownEvent"})))
    monkeypatch.setattr(hook_entry, "get_autorun_bin", lambda: None)
    monkeypatch.setattr(hook_entry, "run_fallback", lambda: hook_entry.fail_after_fallback_error("runtime unavailable"))
    with pytest.raises(SystemExit) as exc:
        hook_entry.main()
    captured = capsys.readouterr()
    response = json.loads(captured.out)
    assert response["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    assert exc.value.code == 0
    assert captured.err == ""


class TestFallbacksUseThePayloadHarness:
    """Every fallback must answer in the shape of the harness that sent the
    payload. Called without one, detection fell back to environment hints: a
    Claude session started from inside Codex (CODEX_THREAD_ID set) got Codex's
    deny at exit 0, which Claude ignores, so a broken install failed open."""

    CLAUDE_GATE = json.dumps({
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "rm x"},
        "session_id": "s",
        "transcript_path": "/home/u/.claude/projects/p/s.jsonl",  # as Claude sends it
    })

    def test_fallback_error_on_a_claude_gate_denies_with_exit_2(self, monkeypatch, capsys):
        hook_entry = load_hook_entry_module()
        monkeypatch.setenv("CODEX_THREAD_ID", "inherited-from-a-parent-codex")
        monkeypatch.setattr(hook_entry.sys, "argv", ["hook_entry.py"])
        monkeypatch.setattr(hook_entry.sys, "stdin", io.StringIO(self.CLAUDE_GATE))

        assert hook_entry.detect_cli_type(json.loads(self.CLAUDE_GATE)) == "claude"
        with pytest.raises(SystemExit) as exc:
            hook_entry.fail_after_fallback_error("Import error")

        assert exc.value.code == 2
        assert "Import error" in capsys.readouterr().err

    def test_autorun_disable_answers_in_the_payload_harness_shape(self, tmp_path):
        env = dict(os.environ, AUTORUN_DISABLE="1", CODEX_THREAD_ID="inherited",
                   AUTORUN_HOME=str(tmp_path))
        env.pop("CLAUDE_PLUGIN_ROOT", None)
        result = subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input=self.CLAUDE_GATE, capture_output=True, text=True, env=env, timeout=10,
        )
        assert result.returncode == 0, result.stderr
        # Claude's no-op, not Codex's empty object.
        assert json.loads(result.stdout).get("continue") is True


def _without_failure_message(response: dict, no_op: dict) -> dict:
    """Remove each harness-native failure-message carrier from a no-op."""
    response = dict(response)
    had_system_message = response.pop("systemMessage", None) is not None
    if "reason" not in no_op:
        response.pop("reason", None)
    if "injectSteps" not in no_op:
        response.pop("injectSteps", None)
    if had_system_message and "continue" not in no_op:
        response.pop("continue", None)
    return response


def _fail_open_cases():
    from autorun.platforms import hook_platforms

    events = ["SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop", "SessionEnd"]
    for platform in hook_platforms():
        for event in events:
            native = platform.autorun_to_harness_cli_events.get(event, event)
            yield pytest.param(platform.name, native, id=f"{platform.name}-{native}")


@pytest.mark.parametrize("cli_type,native_event", list(_fail_open_cases()))
def test_wrapper_fail_open_tells_the_user_what_the_client_path_would(cli_type, native_event, capsys):
    """A lifecycle hook that fails open in the stdlib wrapper must still say
    why, in a field the harness keeps. The wrapper added systemMessage only
    for Gemini and Qwen, so Codex, Pi, Prime, OpenCode and Antigravity users
    saw nothing on a timeout the client path would have reported, and Qwen's
    Stop got fields its own filter strips."""
    from autorun.client import build_daemon_failure_response
    from autorun.core import validate_hook_response

    message = "autorun CLI timed out after 5s"
    client = validate_hook_response(
        native_event, build_daemon_failure_response(native_event, cli_type, message), cli_type
    )
    hook_entry = load_hook_entry_module()
    with pytest.raises(SystemExit):
        hook_entry.fail_open_for_cli(message, cli_type, native_event)
    wrapper = json.loads(capsys.readouterr().out)

    overrides = hook_entry._FAIL_OPEN_MESSAGE_FIELDS.get(cli_type, {})
    carrier = overrides.get(native_event, overrides.get(None, "systemMessage"))
    if carrier == "injectSteps":
        assert message in wrapper["injectSteps"][0]["ephemeralMessage"]
        assert message in client["injectSteps"][0]["ephemeralMessage"]
    elif carrier:
        assert message in wrapper[carrier], (cli_type, native_event, wrapper)
        assert message in client[carrier], (cli_type, native_event, client)
    else:
        assert message not in json.dumps(wrapper)
        assert message not in json.dumps(client)
