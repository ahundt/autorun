"""Pi's in-process extension routes native events through autorun's daemon.

The tests use redirected homes and synthetic sockets only. They never load the
user's Pi configuration or contact a model provider.
"""

from __future__ import annotations

import json
import time
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
MARKETPLACE_ROOT = Path(__file__).resolve().parents[3]
PI_TEMPLATE = PLUGIN_ROOT / "src" / "autorun" / "pi_template"
BRIDGE_SOURCE = PLUGIN_ROOT / "src" / "autorun" / "bridge_template" / "daemon-client.mjs"


def _find_javascript_runtime(which=shutil.which) -> str | None:
    return which("bun") or which("node")


JAVASCRIPT_RUNTIME = _find_javascript_runtime()


def _javascript_command(driver: Path, *, strip_types: bool = False) -> list[str]:
    """Prefer Bun for Pi fixtures, with Node as the portable fallback."""
    assert JAVASCRIPT_RUNTIME is not None
    command = [JAVASCRIPT_RUNTIME]
    if Path(JAVASCRIPT_RUNTIME).name.startswith("bun"):
        # Never fetch a missing import from npm: a fixture must not depend on
        # the network (the OpenCode shim's optional import hung this way).
        command.append("--no-install")
    if strip_types and Path(JAVASCRIPT_RUNTIME).name == "node":
        command.append("--experimental-strip-types")
    command.append(str(driver))
    return command


def test_pi_fixture_runtime_prefers_bun_and_keeps_node_as_fallback():
    calls = []

    def both(name):
        calls.append(name)
        return f"/tools/{name}"

    assert _find_javascript_runtime(both) == "/tools/bun"
    assert calls == ["bun"]

    def node_only(name):
        return None if name == "bun" else "/tools/node"

    assert _find_javascript_runtime(node_only) == "/tools/node"
    assert _find_javascript_runtime(lambda _name: None) is None


@pytest.mark.parametrize("cli_type", ["pi", "prime"])
@pytest.mark.parametrize("degraded", [True, False])
def test_tool_allow_delivers_a_degraded_notice_as_a_message_and_a_warning_in_the_tool_result(tmp_path, cli_type, degraded):
    from autorun import client
    from autorun.platforms import PLATFORMS
    response = (client.degraded_tool_response({"hook_event_name": "PreToolUse", "tool_name": "read"}, cli_type, "daemon_response_timeout")
                if degraded else PLATFORMS[cli_type].hook_protocol.pretool_response("allow", "healthy hint", "PreToolUse"))
    result, _ = _run_pi_adapter_driver(tmp_path, [response, {}], '''
import extension from "__EXTENSION__";
const handlers = new Map(), messages = [];
const pi = {registerCommand() {}, registerTool() {}, on(name, callback) { handlers.set(name, callback); },
  sendMessage(message, options) { messages.push({message, options}); }};
extension(pi);
const ctx = {cwd: "/sandbox", sessionManager: { getSessionId: () => "notice-session", getSessionFile: () => undefined,
  buildSessionContext: () => ({messages: []}) }};
const result = await handlers.get("tool_call")({toolName: "read", toolCallId: "c1", input: {}}, ctx);
const after = await handlers.get("tool_result")({toolName: "read", toolCallId: "c1", input: {},
  content: [{type: "text", text: "contents"}], isError: false}, ctx);
console.log(JSON.stringify({result: result ?? null, messages, after: after ?? null}));
''', cli_type=cli_type)
    assert result["result"] is None
    assert len(result["messages"]) == int(degraded)
    texts = [part["text"] for part in (result["after"] or {}).get("content", [])]
    assert texts == ([] if degraded else ["contents", "healthy hint"])
    if degraded:
        delivered = result["messages"][0]
        from autorun.platforms import format_commands_for_cli
        assert format_commands_for_cli(client.DEGRADED_NOTICE, cli_type) in delivered["message"]["content"]
        assert delivered["message"]["display"] is True
        assert delivered["options"] == {"triggerTurn": False, "deliverAs": "nextTurn"}


def test_pi_platform_declares_native_runtime_contract():
    from autorun.platforms import PLATFORMS

    pi = PLATFORMS["pi"]
    assert pi.binary == "pi"
    assert pi.config_dir == "~/.pi/agent/"
    assert pi.config_dir_env_vars == ("PI_CODING_AGENT_DIR",)
    assert pi.detect_env_vars == ("PI_CODING_AGENT", "PI_SESSION_ID")
    assert pi.standalone_session_env_vars == ("PI_SESSION_ID",)
    assert pi.loads_shared_agents_skills is True
    assert pi.hook_protocol.name == "pi"
    assert pi.tool_names["bash"] == "bash"
    assert pi.command_display_prefix == "/ar "
    assert pi.task_management_style == "task_tools"
    assert pi.task_create_tools == frozenset({"TaskCreate"})
    assert pi.task_update_tools == frozenset({"TaskUpdate"})
    assert pi.task_review_tools == frozenset({"TaskList", "TaskGet"})


def test_pi_active_tools_normalization_distinguishes_unknown_empty_and_known():
    from autorun.core import EventContext, normalize_hook_payload

    base = {
        "hook_event_name": "PreToolUse",
        "session_id": "capability-normalization",
        "cli_type": "pi",
    }
    assert normalize_hook_payload(base)["active_tools"] is None
    assert normalize_hook_payload({**base, "active_tools": []})["active_tools"] == frozenset()
    assert normalize_hook_payload(
        {**base, "active_tools": ["read", "TaskUpdate", "read"]}
    )["active_tools"] == frozenset({"read", "TaskUpdate"})
    for malformed in ("read", [1], ["  "], ["read", 1], ["read", ""]):
        assert normalize_hook_payload(
            {**base, "active_tools": malformed}
        )["active_tools"] is None

    ctx = EventContext(
        session_id="known-empty-tools",
        event="PreToolUse",
        cli_type="pi",
        active_tools=frozenset(),
    )
    assert ctx.active_tools == frozenset()


def test_pi_has_one_installer_step_row_and_dedicated_extension_step():
    from autorun.installer import steps
    from autorun.platforms import PLATFORMS

    assert "pi" in PLATFORMS
    assert "pi" in steps.STEPS
    assert steps.pi_extension_step in steps.STEPS["pi"]
    assert steps.opencode_shim_step not in steps.STEPS["pi"]


def _install_pi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from autorun.installer import entrypoint

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(home / ".pi" / "agent"))
    monkeypatch.setattr(entrypoint, "_marketplace_root", lambda: MARKETPLACE_ROOT)
    monkeypatch.setattr(
        entrypoint.shutil,
        "which",
        lambda name: "/opt/homebrew/bin/pi" if name == "pi" else None,
    )
    monkeypatch.setattr(
        entrypoint,
        "_run",
        lambda argv: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    assert entrypoint.install_plugins("ar", conductor=False, tool=False) == 0
    return home


def test_pi_install_is_owned_idempotent_and_preserves_other_extensions(tmp_path, monkeypatch):
    from autorun.installer import entrypoint
    from autorun.installer.fs import TreeManifest

    home = _install_pi(tmp_path, monkeypatch)
    extension_root = home / ".pi" / "agent" / "extensions"
    extension_root.mkdir(parents=True)
    installed = home / ".pi" / "agent" / "packages" / "ar"
    extension = installed / "extensions" / "autorun"
    stranger = extension_root / "mine.ts"
    stranger.write_text("export default () => {}\n", encoding="utf-8")

    assert (extension / "index.ts").is_file()
    assert (extension / "daemon-client.mjs").is_file()
    assert (installed / ".autorun-owned").is_file()

    obsolete = installed / "obsolete-owned-runtime.ts"
    obsolete.write_text("stale\n", encoding="utf-8")
    marker = TreeManifest.of(installed, "ar").as_payload()
    (installed / ".autorun-owned").write_text(
        json.dumps(marker, indent=2) + "\n", encoding="utf-8"
    )

    assert entrypoint.install_plugins("ar", conductor=False, tool=False) == 0
    assert not obsolete.exists(), "reinstall must replace the complete owned Pi runtime"
    assert stranger.is_file()

    assert entrypoint.uninstall_plugins("ar") == 0
    assert not installed.exists()
    assert stranger.is_file()


def test_pi_uninstall_preserves_a_user_modified_owned_extension(tmp_path, monkeypatch):
    from autorun.installer import entrypoint

    home = _install_pi(tmp_path, monkeypatch)
    installed = home / ".pi" / "agent" / "packages" / "ar"
    sibling = installed.parent / "sibling.ts"
    sibling.write_text("export default () => {}\n", encoding="utf-8")
    index = installed / "extensions" / "autorun" / "index.ts"
    index.write_text(
        "// user customization\n", encoding="utf-8"
    )

    assert entrypoint.uninstall_plugins("ar") == 0
    assert installed.is_dir(), "uninstall must preserve a user-modified owned tree"
    assert index.read_text(encoding="utf-8") == (
        "// user customization\n"
    )
    assert sibling.is_file()


def test_pi_development_install_uses_redirected_runtime_roots(tmp_path, monkeypatch):
    live_home = Path.home()
    live_extension = live_home / ".pi" / "agent" / "packages" / "ar"
    before = {
        path.relative_to(live_extension): path.read_bytes()
        for path in live_extension.rglob("*")
        if path.is_file()
    } if live_extension.is_dir() else None
    home = _install_pi(tmp_path, monkeypatch)
    installed = (
        home / ".pi" / "agent" / "packages" / "ar" /
        "extensions" / "autorun" / "index.ts"
    )
    text = installed.read_text(encoding="utf-8")

    autorun_home = Path(os.environ["AUTORUN_HOME"])
    # The installer writes str(Path) through json.dumps, so compare the
    # staged JSON form: on Windows the backslashes are escaped in the file
    # and a raw str(Path) comparison never matches.
    assert json.dumps(str(autorun_home / "daemon.sock")) in text
    assert json.dumps(str(autorun_home / "daemon.port")) in text
    assert json.dumps(str(live_home / ".autorun"))[1:-1] not in text
    after = {
        path.relative_to(live_extension): path.read_bytes()
        for path in live_extension.rglob("*")
        if path.is_file()
    } if live_extension.is_dir() else None
    assert after == before, "isolated development install changed the live Pi extension"


@pytest.mark.skipif(shutil.which("pi") is None, reason="Pi is required for extension dogfood")
def test_pi_print_mode_command_is_visible_without_calling_a_model(tmp_path, monkeypatch):
    home = _install_pi(tmp_path, monkeypatch)
    result = subprocess.run(
        [
            shutil.which("pi"),
            "--no-context-files",
            "--no-skills",
            "--no-prompt-templates",
            "--no-session",
            "-p",
            "/ar st",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={
            **os.environ,
            "HOME": str(home),
            "USERPROFILE": str(home),
            "PI_CODING_AGENT_DIR": str(home / ".pi" / "agent"),
            "PI_SKIP_VERSION_CHECK": "1",
            "PI_OFFLINE": "1",
        },
    )

    assert result.returncode == 0, result.stderr
    # Pi reserves print-mode stdout for model output and redirects extension
    # writes to stderr. The command must still be visible without a model call.
    # Either answer shows the extension handled `/ar st` itself: the bridge's
    # refusal when this worker has no daemon, or the status when an earlier
    # test in the same worker left one running in the shared test runtime.
    shown = result.stdout + result.stderr
    assert "autorun daemon unreachable" in shown or "AutoFile policy" in shown, shown
    assert "extension error" not in result.stderr.lower()


class _SyntheticDaemon:
    """A listener the bridge reaches the way it reaches autorun's daemon.

    Where the OS has AF_UNIX that is a Unix socket. Elsewhere (Windows) it is
    loopback TCP with ``daemon.port`` and ``daemon.token`` written side by side,
    as ``ipc.start_server`` publishes them, and every connection must open
    with the token line before its request.
    """

    TOKEN = "synthetic-daemon-token"
    TRANSPORT = "unix" if hasattr(socket, "AF_UNIX") else "tcp"

    def __init__(self, tmp_path: Path, backlog: int):
        self.transport = self.TRANSPORT
        runtime = tmp_path / "daemon"
        runtime.mkdir()
        self.port_file = str(runtime / "daemon.port")
        # AF_UNIX paths are limited to ~104 bytes, too short for tmp_path.
        unix_path = Path("/tmp") / f"arpi-{os.getpid()}-{tmp_path.name[-5:]}.sock"
        self.socket_path = str(unix_path if self.transport == "unix" else runtime / "absent.sock")
        if self.transport == "unix":
            unix_path.unlink(missing_ok=True)
            self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.server.bind(self.socket_path)
        else:
            self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server.bind(("127.0.0.1", 0))
            (runtime / "daemon.token").write_text(self.TOKEN, encoding="utf-8")
            Path(self.port_file).write_text(str(self.server.getsockname()[1]), encoding="utf-8")
        self.server.listen(backlog)

    def accept(self) -> socket.socket:
        """The next connection, past its token line when there is one."""
        conn, _ = self.server.accept()
        if self.transport == "tcp":
            line = b""
            while not line.endswith(b"\n"):  # byte at a time: leave the request unread
                byte = conn.recv(1)
                if not byte:
                    break
                line += byte
            assert line.strip() == self.TOKEN.encode(), f"bridge sent {line!r} before its request"
        return conn

    def close(self) -> None:
        self.server.close()
        if self.transport == "unix":
            Path(self.socket_path).unlink(missing_ok=True)


def _run_pi_adapter_driver(
    tmp_path: Path,
    responses: list[dict],
    script: str,
    *,
    cli_type: str = "pi",
) -> tuple[dict, list[dict]]:
    """Execute the staged TypeScript adapter against a synthetic daemon."""
    daemon = _SyntheticDaemon(tmp_path, backlog=len(responses))
    frames: list[dict] = []

    def serve():
        try:
            for response in responses:
                conn = daemon.accept()
                with conn:
                    data = b""
                    while not data.endswith(b"\n"):
                        data += conn.recv(65536)
                    frames.append(json.loads(data))
                    # A callable answers from the frame, e.g. through autorun's real daemon.
                    answer = response(frames[-1]) if callable(response) else response
                    conn.sendall((json.dumps(answer) + "\n").encode())
        finally:
            daemon.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    extension_dir = tmp_path / "extension"
    extension_dir.mkdir()
    source = (PI_TEMPLATE / "extensions" / "autorun" / "index.ts").read_text(encoding="utf-8")
    source = source.replace("__AUTORUN_SOCKET__", json.dumps(daemon.socket_path))
    source = source.replace("__AUTORUN_PORT_FILE__", json.dumps(daemon.port_file))
    source = source.replace("__AUTORUN_HOOK_ENTRY_COMMAND__", "[]")
    source = source.replace("__AUTORUN_CLI_TYPE__", json.dumps(cli_type))
    (extension_dir / "index.ts").write_text(source, encoding="utf-8")
    shutil.copy2(BRIDGE_SOURCE, extension_dir / "daemon-client.mjs")
    driver = tmp_path / "driver.mjs"
    driver.write_text(script.replace("__EXTENSION__", (extension_dir / "index.ts").as_uri()), encoding="utf-8")
    result = subprocess.run(
        _javascript_command(driver, strip_types=True),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    thread.join(timeout=10)
    assert result.returncode == 0, result.stderr
    assert not thread.is_alive(), f"adapter sent {len(frames)} of {len(responses)} expected frames"
    return json.loads(result.stdout), frames


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
@pytest.mark.parametrize(("cli_type", "tool_package", "throws", "registers", "warnings"), [
    pytest.param("pi", "pi-subagents", False, True, 0, id="loaded-package"),
    pytest.param("pi", None, False, False, 0, id="no-subagent-tool"),
    pytest.param("prime", "pi-subagents", False, False, 0, id="prime"),
    pytest.param("pi", "unrelated-plugin", False, False, 0, id="unrelated-subagent-tool"),
    pytest.param("pi", "pi-subagents", False, False, 1, id="missing-export"),
    pytest.param("pi", "pi-subagents", True, True, 0, id="throwing-disposer"),
])
def test_pi_requires_child_bridge_for_the_loaded_subagents_package(tmp_path, cli_type, tool_package, throws, registers, warnings):
    if tool_package:
        package = tmp_path / "subagents"
        package.mkdir()
        (package / "index.js").write_text("", encoding="utf-8")
        exports = {".": "./index.js"}
        if not warnings:
            exports["./required-child-extensions"] = "./required.mjs"
        (package / "package.json").write_text(json.dumps({
            "name": tool_package,
            "type": "module",
            "exports": exports,
        }), encoding="utf-8")
        (package / "required.mjs").write_text("""
export function registerRequiredChildExtensions(registration) {
  globalThis.registrations.push(registration);
  return { dispose() {
    globalThis.disposals.push(registration.sessionId);
    if (__THROWS__) throw new Error("fixture disposer failed");
  } };
}
""".replace("__THROWS__", json.dumps(throws)), encoding="utf-8")
    # Exercise replacement without prior shutdown, then shutdown of the new session.
    # The old-package case starts just once to check for one warning per start.
    sessions = ["pi-parent"] if warnings else ["pi-parent", "pi-next"]
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{}] * (2 * len(sessions) + 1),
        '''import extension from "__EXTENSION__";
import {fileURLToPath} from "node:url";
const handlers = new Map();
globalThis.registrations = [];
globalThis.disposals = [];
const notifications = [];
let id;
extension({
  registerCommand() {}, registerTool() {}, sendMessage() {},
  on(name, fn) { handlers.set(name, fn); },
  getAllTools() { return __HAS_SUBAGENT__ ? [{name:"subagent", sourceInfo:{
    path:fileURLToPath(new URL("./subagents/index.js", import.meta.url)),
  }}] : []; },
});
const ctx = {cwd:"/sandbox", mode:"rpc", ui:{notify(message, level) { notifications.push({message, level}); }},
  sessionManager:{getSessionId:()=>id, getSessionFile:()=>undefined,
    getBranch:()=>[], buildSessionContext:()=>({messages:[]})}};
for (id of __SESSIONS__) {
  await handlers.get("session_start")({reason:id === "pi-parent" ? "startup" : "new"}, ctx);
}
await handlers.get("session_shutdown")({reason:"quit"}, ctx);
console.log(JSON.stringify({registrations, disposals, notifications}));
'''.replace("__HAS_SUBAGENT__", json.dumps(tool_package is not None))
        .replace("__SESSIONS__", json.dumps(sessions)),
        cli_type=cli_type,
    )
    assert len(result["notifications"]) == warnings, result["notifications"]
    for notice in result["notifications"]:
        assert notice["level"] == "warning"
        assert "Autorun could not require its bridge in Pi subagents" in notice["message"]
    assert [(frame["hook_event_name"], frame["session_id"]) for frame in frames] == [
        *(event for session in sessions for event in [("AutorunOperation", session), ("SessionStart", session)]),
        ("SessionEnd", sessions[-1]),
    ]
    expected = sessions if registers else []
    assert [row["sessionId"] for row in result["registrations"]] == expected
    for row in result["registrations"]:
        assert row["extensions"] == [{
            "id": "autorun",
            "path": str(tmp_path / "extension" / "index.ts"),
        }]
    assert result["disposals"] == expected


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_active_tool_introspection_failure_keeps_bridge_events_live(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{}, {}],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const pi = {
  registerCommand() {}, registerTool() {}, sendMessage() {},
  on(name, handler) { handlers.set(name, handler); },
  getActiveTools() { throw new Error("introspection unavailable"); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc", isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify() {} },
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    getBranch: () => [], buildSessionContext: () => ({ messages: [] }),
  },
};
await handlers.get("session_start")({ reason: "startup" }, ctx);
console.log(JSON.stringify({ survived: true }));
''',
    )

    assert result == {"survived": True}
    assert all("active_tools" not in frame for frame in frames)


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_callbacks_separate_display_work_and_continuation_channels(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [
            {"systemMessage": "status", "_autorun_bridge": {"starts_agent_turn": False}},
            {"systemMessage": "start work", "_autorun_bridge": {"starts_agent_turn": True}},
            {"decision": "block", "reason": "continue work"},
        ],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const commands = new Map();
const sent = [], users = [], notices = [];
const pi = {
  registerCommand(name, value) { commands.set(name, value); },
  registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  getActiveTools() { return ["read", "bash", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"]; },
  sendMessage(message, options) { sent.push({ message, options }); },
  sendUserMessage(message, options) { users.push({ message, options }); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "interactive",
  isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify(message, level) { notices.push({ message, level }); } },
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [{ role: "assistant", content: [{ type: "text", text: "done" }] }] }),
  },
};
await commands.get("ar").handler("st", ctx);
await commands.get("ar").handler("go build it", ctx);
await handlers.get("agent_settled")({}, ctx);
console.log(JSON.stringify({ sent, users, notices }));
''',
    )

    assert result["users"] == []
    assert result["notices"] == [{"message": "status", "level": "info"}]
    assert [item["message"]["customType"] for item in result["sent"]] == [
        "autorun-command",
        "autorun-continuation",
    ]
    assert all(item["options"]["triggerTurn"] is True for item in result["sent"])
    assert frames[0]["inprocess_capabilities"] == [
        "response_projection_v2", "task_operations_v1"
    ]
    assert frames[0]["active_tools"] == [
        "read", "bash", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet",
    ]
    assert "agent_id" not in frames[0]
    assert "agent_type" not in frames[0]


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
@pytest.mark.parametrize("cli_type", ["pi", "prime"])
def test_pi_family_delivers_session_start_context_and_allowed_stop_notice(tmp_path, cli_type):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [
            {"_autorun_bridge": {"operation": "task_reproject_v1", "tasks": []}},
            {"systemMessage": "Session policy loaded"},
            {"systemMessage": "Waiting on you: approve the release"},
        ],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const sent = [], notices = [];
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  getActiveTools() { return []; },
  sendMessage(message, options) { sent.push({ message, options }); },
  sendUserMessage() {},
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "interactive", isIdle: () => true,
  hasPendingMessages: () => false,
  ui: { notify(message, level) { notices.push({ message, level }); } },
  sessionManager: {
    getSessionId: () => "main-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }), getBranch: () => [],
  },
};
await handlers.get("session_start")({ reason: "startup" }, ctx);
await handlers.get("agent_settled")({}, ctx);
console.log(JSON.stringify({ sent, notices }));
''',
        cli_type=cli_type,
    )

    assert [frame["hook_event_name"] for frame in frames] == [
        "AutorunOperation", "SessionStart", "Stop",
    ]
    assert result["sent"] == [
        {
            "message": {
                "customType": "autorun-session-start",
                "content": "Session policy loaded",
                "display": True,
            },
            "options": {"triggerTurn": False, "deliverAs": "nextTurn"},
        }
    ]
    assert result["notices"] == [
        {"message": "Waiting on you: approve the release", "level": "info"}
    ]


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
@pytest.mark.parametrize("cli_type", ["pi", "prime"])
def test_restricted_child_frames_effective_tools_identity_and_subagent_stop(tmp_path, cli_type):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{}, {}],
        '''process.env.PI_SUBAGENT_CHILD = "1";
process.env.PI_SUBAGENT_RUN_ID = "run-42";
process.env.PI_SUBAGENT_CHILD_AGENT = "worker";
process.env.PI_SUBAGENT_CHILD_INDEX = "3";
const { default: extension } = await import("__EXTENSION__");
const handlers = new Map();
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  getActiveTools() { return ["read", "grep", "find", "bash", "contact_supervisor"]; },
  sendMessage() { throw new Error("a SubagentStop must not request a continuation"); },
  sendUserMessage() {},
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "interactive",
  isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify() {} },
  sessionManager: {
    getSessionId: () => "child-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }), getBranch: () => [],
  },
};
await handlers.get("before_agent_start")({ prompt: "continue" }, ctx);
await handlers.get("agent_settled")({}, ctx);
console.log(JSON.stringify({ ok: true }));
''',
        cli_type=cli_type,
    )

    assert result == {"ok": True}
    assert [frame["hook_event_name"] for frame in frames] == [
        "UserPromptSubmit", "SubagentStop",
    ]
    for frame in frames:
        assert frame["active_tools"] == [
            "read", "grep", "find", "bash", "contact_supervisor",
        ]
        assert frame["agent_id"] == "run-42:3"
        assert frame["agent_type"] == "worker"
        assert frame["cli_type"] == cli_type


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_parent_session_metadata_alone_does_not_classify_main_as_child(tmp_path):
    _result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{}],
        '''process.env.PI_SUBAGENT_PARENT_SESSION = "parent-only";
delete process.env.PI_SUBAGENT_CHILD;
const { default: extension } = await import("__EXTENSION__");
const handlers = new Map();
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  getActiveTools() { return []; }, sendMessage() {}, sendUserMessage() {},
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "interactive", isIdle: () => true,
  hasPendingMessages: () => false, ui: { notify() {} },
  sessionManager: {
    getSessionId: () => "main-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }), getBranch: () => [],
  },
};
await handlers.get("agent_settled")({}, ctx);
console.log(JSON.stringify({ ok: true }));
''',
    )

    assert frames[0]["hook_event_name"] == "Stop"
    assert frames[0]["active_tools"] == []
    assert "agent_id" not in frames[0]
    assert "agent_type" not in frames[0]


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_ordinary_text_that_merely_starts_like_a_command_reaches_the_ai(tmp_path):
    """A prefix is not a command, and only the daemon can tell them apart.

    ``ar-`` is a registered spelling on every harness, so the guard is right to
    look at it — but it claimed the input on the prefix alone and answered
    ``handled`` whatever came back. A prompt like ``ar-archive the release
    notes`` was swallowed: the model never saw it and the user got a notice
    about an unknown command.

    The daemon already answers this. ``response_projection_v2`` attaches
    ``_autorun_bridge`` only when ``_find_command`` matched, so its absence is
    the "this was just text" signal the guard has to honour.
    """
    result, _frames = _run_pi_adapter_driver(
        tmp_path,
        [
            {"systemMessage": "unknown command"},
            {"systemMessage": "status", "_autorun_bridge": {"starts_agent_turn": False}},
        ],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const notices = [];
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  sendMessage() {}, sendUserMessage() {},
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "interactive",
  isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify(message, level) { notices.push({ message, level }); } },
  sessionManager: { getSessionId: () => "pi-session", getSessionFile: () => undefined },
};
const prose = await handlers.get("input")({ text: "ar-archive the release notes" }, ctx);
const command = await handlers.get("input")({ text: "ar-status" }, ctx);
console.log(JSON.stringify({ prose, command, notices }));
''',
    )

    assert result["prose"]["action"] == "continue", (
        "ordinary prose starting with a command prefix was consumed, so the AI "
        f"never received it: {result['prose']}"
    )
    assert result["command"]["action"] == "handled", (
        f"a real command must still be claimed: {result['command']}"
    )
    assert result["notices"] == [{"message": "status", "level": "info"}], (
        f"only the matched command may report to the user: {result['notices']}"
    )


def test_one_typed_command_dispatches_once_even_if_pi_emits_both_events(tmp_path):
    """Two claim paths, one command: at most one of them may act.

    The extension both registers an ``ar`` command and watches raw input, so a
    reasonable worry is that Pi delivers a registered command to the handler
    *and* to the input hook, running one control command twice — two daemon
    frames, two notices, and for a mutating command two state changes.

    It cannot, and the reason is the separator rather than anything Pi does.
    ``registerCommand("ar")`` claims the space-separated spelling `/ar st`,
    while the input guard's `^\\/?ar[:\\-]` requires `:` or `-` immediately
    after `ar`, which that spelling never has. The colon spelling `/ar:st` is
    the mirror image: no command named `ar:st` is registered, so only the input
    hook sees it. Feeding *both* paths both spellings is what makes that
    independent of which events Pi chooses to emit — the property holds even
    under the worst assumption about the host.
    """
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        # One staged response, because one dispatch is the claim. The driver
        # fails if the adapter asks for a second, which is the assertion.
        [{"systemMessage": "status", "_autorun_bridge": {"starts_agent_turn": False}}],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const commands = new Map();
const notices = [];
const pi = {
  registerCommand(name, value) { commands.set(name, value); },
  registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  sendMessage() {}, sendUserMessage() {},
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "interactive",
  isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify(message, level) { notices.push({ message, level }); } },
  sessionManager: { getSessionId: () => "pi-session", getSessionFile: () => undefined },
};
// The slash spelling Pi routes to the registered command, offered to both.
const spaced = await handlers.get("input")({ text: "/ar st" }, ctx);
// The colon spelling, offered to both: no `ar:st` command exists to run.
const colon = await handlers.get("input")({ text: "/ar:st" }, ctx);
console.log(JSON.stringify({
  spaced, colon, notices, registered: [...commands.keys()],
}));
''',
    )

    assert result["registered"] == ["ar"], result["registered"]
    assert result["spaced"]["action"] == "continue", (
        "the input hook also claimed the spelling registerCommand owns, so a "
        f"single /ar st would run twice: {result['spaced']}"
    )
    assert result["colon"]["action"] == "handled", result["colon"]
    assert len(result["notices"]) == 1, f"one command, two notices: {result['notices']}"
    commands_sent = [f for f in frames if f.get("hook_event_name") == "UserPromptSubmit"]
    assert len(commands_sent) == 1, f"one command reached the daemon twice: {commands_sent}"


def _tool_call_driver(command: str) -> str:
    """Drive one ``tool_call`` callback through the staged adapter."""
    return '''import extension from "__EXTENSION__";
const handlers = new Map();
const pi = { registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); } };
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc",
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
const decision = await handlers.get("tool_call")({ toolName: "bash", input: { command: __COMMAND__ } }, ctx);
console.log(JSON.stringify({ decision }));
'''.replace("__COMMAND__", json.dumps(command))


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_tool_call_returns_native_block_without_executing_tool(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{
            "hookSpecificOutput": {
                "permissionDecision": "deny",
                "permissionDecisionReason": "blocked safely",
            }
        }],
        _tool_call_driver("rm sample"),
    )

    assert result["decision"] == {"block": True, "reason": "blocked safely"}
    assert frames[0]["tool_input"] == {"command": "rm sample"}


def _recorded_pi_deny(cwd: Path, command: str) -> dict:
    """Record autorun's own PreToolUse answer for Pi from a real hook process.

    The test above hands the adapter a deny this file wrote by hand, so it can
    only prove the adapter reshapes whatever it is given. autorun is the party
    that actually produces that deny, and it costs nothing to ask: one
    ``hook_entry.py --cli pi`` process, no daemon, no model. Recording the tape
    from the real producer at test time is what keeps it from drifting the way
    a pasted literal does.
    """
    from autorun.platforms import PLATFORMS
    from e2e_support import run_isolated_hook

    completed = run_isolated_hook(
        plugin_root=PLUGIN_ROOT,
        hook_script=PLUGIN_ROOT / "hooks" / "hook_entry.py",
        cli="pi",
        payload={
            "hook_event_name": "PreToolUse",
            "session_id": f"pi-recorded-deny-{os.getpid()}-{cwd.name[-8:]}",
            "cwd": str(cwd),
            "tool_name": PLATFORMS["pi"].tool_names["bash"],
            "tool_input": {"command": command},
        },
        cwd=cwd,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


@pytest.mark.timeout(120)
@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_adapter_blocks_with_the_reason_autorun_actually_emits(tmp_path):
    """Replay autorun's recorded deny, not an invented one, through the adapter.

    This is the free half of Pi's ``rm`` guard. It joins the two halves nothing
    else connects: the Python side really denies ``rm`` for ``cli_type=pi``, and
    the TypeScript side really turns that exact payload into Pi's native
    ``{ block, reason }``. What it cannot show is that Pi hands the adapter the
    ``toolName``/``input`` shape assumed here — only a live Pi can, which is
    ``test_pi_e2e_real_money.py``'s job.
    """
    probe = tmp_path / "probe.txt"
    probe.write_text("probe\n", encoding="utf-8")
    command = f"rm {probe}"

    recorded = _recorded_pi_deny(tmp_path, command)
    reason = recorded["hookSpecificOutput"]["permissionDecisionReason"]
    assert recorded["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "trash" in reason
    # Pi spells its commands "/ar ok rm"; Claude's "/ar:ok rm" here would mean
    # the deny was rendered for the wrong harness.
    assert "/ar ok rm" in reason, reason

    result, frames = _run_pi_adapter_driver(tmp_path, [recorded], _tool_call_driver(command))

    assert result["decision"] == {"block": True, "reason": reason}
    assert frames[0]["tool_input"] == {"command": command}
    assert probe.is_file(), "a blocked tool_call must never reach the shell"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_callbacks_preserve_transcript_and_tool_result_fields(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [
            {"systemMessage": "prompt context", "hookSpecificOutput": {"additionalContext": "prompt context"}},
            {"systemMessage": "tool context"},
            {"decision": "block", "reason": "continue"},
        ],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  sendMessage() {},
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc", isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify() {} },
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => "/sandbox/session.jsonl",
    buildSessionContext: () => ({ messages: [
      { role: "user", content: [{ type: "text", text: "earlier" }] },
      { role: "assistant", content: [{ type: "text", text: "AUTORUN_INITIAL_TASKS_COMPLETED" }] },
    ] }),
  },
};
const before = await handlers.get("before_agent_start")({ prompt: "current" }, ctx);
const original = {
  toolName: "read", input: { path: "image.png" },
  content: [{ type: "image", data: "abc", mimeType: "image/png" }],
  details: { source: "disk" }, isError: true, usage: { totalTokens: 12 },
};
const tool = await handlers.get("tool_result")(original, ctx);
await handlers.get("agent_settled")({}, ctx);
console.log(JSON.stringify({ before, tool }));
''',
    )

    assert result["before"]["message"]["content"] == "prompt context"
    assert result["tool"]["content"][0]["type"] == "image"
    assert result["tool"]["content"][-1] == {"type": "text", "text": "tool context"}
    assert result["tool"]["details"] == {"source": "disk"}
    assert result["tool"]["isError"] is True
    assert result["tool"]["usage"] == {"totalTokens": 12}
    assert [frame["hook_event_name"] for frame in frames] == [
        "UserPromptSubmit", "PostToolUse", "Stop"
    ]
    assert frames[0]["prompt"] == "current"
    assert frames[0]["session_transcript"][-1]["role"] == "assistant"
    assert "AUTORUN_INITIAL_TASKS_COMPLETED" in json.dumps(frames[2]["session_transcript"])


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_aborted_settle_does_not_restart_the_cancelled_turn(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{"decision": "block", "reason": "continue"}],
        '''import extension from "__EXTENSION__";
const handlers = new Map(), sent = [];
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  sendMessage(message, options) { sent.push({ message, options }); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc", isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify() {} },
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
await handlers.get("agent_settled")({ aborted: true }, ctx);
await handlers.get("session_shutdown")({}, ctx);
console.log(JSON.stringify({ sent }));
''',
    )

    assert result["sent"] == []
    assert [frame["hook_event_name"] for frame in frames] == ["SessionEnd"]


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_settled_queues_only_one_continuation_until_next_agent_start(tmp_path):
    result, _frames = _run_pi_adapter_driver(
        tmp_path,
        [
            {"decision": "block", "reason": "first"},
            {"decision": "block", "reason": "next generation"},
        ],
        '''import extension from "__EXTENSION__";
const handlers = new Map(), sent = [];
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  sendMessage(message, options) { sent.push({ message, options }); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc", isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify() {} },
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
await handlers.get("agent_settled")({}, ctx);
await handlers.get("agent_settled")({}, ctx);
await handlers.get("agent_start")({}, ctx);
await handlers.get("agent_settled")({}, ctx);
console.log(JSON.stringify({ sent }));
''',
    )

    assert [item["message"]["content"] for item in result["sent"]] == [
        "first", "next generation"
    ]


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_registers_sequential_task_tools_and_routes_mutations_through_posttool(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [
            {"_autorun_bridge": {"operation": "task_next_id_v1", "task_id": "7"}},
            {
                "_autorun_bridge": {
                    "task_snapshot": {
                        "id": "7", "subject": "Build", "status": "pending",
                        "metadata": {"source": "pi_task_tool"},
                    }
                }
            },
            {
                "_autorun_bridge": {
                    "operation": "task_list_v1",
                    "tasks": [{"id": "existing", "subject": "Existing", "status": "pending"}],
                    "total": 1,
                    "truncated": False,
                }
            },
        ],
        '''import extension from "__EXTENSION__";
const handlers = new Map(), tools = new Map();
const pi = {
  registerCommand() {}, on(name, handler) { handlers.set(name, handler); },
  registerTool(tool) { tools.set(tool.name, tool); }, sendMessage() {},
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc", isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify() {} },
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
const created = await tools.get("TaskCreate").execute(
  "call-create", { subject: "Build" },
  new AbortController().signal, undefined, ctx,
);
const receipt = await handlers.get("tool_result")({
  toolName: "TaskCreate",
  input: { subject: "Build" },
  content: created.content, details: created.details, isError: false,
}, ctx);
const listed = await tools.get("TaskList").execute(
  "call-list", {}, new AbortController().signal, undefined, ctx,
);
console.log(JSON.stringify({
  names: [...tools.keys()],
  modes: [...tools.values()].map(tool => tool.executionMode),
  createRequired: tools.get("TaskCreate").parameters.required,
  updateProperties: Object.keys(tools.get("TaskUpdate").parameters.properties),
  created, receipt, listed,
}));
''',
    )

    assert result["names"] == ["TaskCreate", "TaskUpdate", "TaskList", "TaskGet"]
    assert result["modes"] == ["sequential", "sequential", "sequential", "sequential"]
    assert result["createRequired"] == ["subject"]
    # The daemon mints the id, so it is the session's next sequential integer
    # (Claude Code shape: TaskUpdate(taskId=7)), not a 35-character random string.
    assert result["created"]["details"]["task"]["id"] == "7"
    assert result["created"]["content"] == [{"type": "text", "text": "Created task 7: Build"}]
    assert "addBlockedBy" in result["updateProperties"]
    assert result["receipt"]["details"]["taskSnapshot"]["id"] == "7"
    assert result["listed"]["details"]["tasks"][0]["id"] == "existing"
    assert frames[0]["inprocess_operation"] == "task_next_id_v1"
    assert "task_operations_v1" in frames[0]["inprocess_capabilities"]
    # task operations read state only, so they carry no transcript projection
    assert "session_transcript" not in frames[0] and "session_transcript" not in frames[2]
    assert frames[0]["session_id"] == "pi-session" and frames[0]["cwd"] == "/sandbox"
    assert frames[1]["hook_event_name"] == "PostToolUse"
    assert "session_transcript" in frames[1]
    assert frames[1]["tool_result"]["task"]["id"] == "7"
    assert frames[2]["inprocess_operation"] == "task_list_v1"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_task_create_falls_back_to_a_prefixed_random_id_without_a_daemon_mint(tmp_path):
    """A daemon that returns no id must not stop task creation: the extension
    falls back to a harness-prefixed random id that the PostToolUse receipt
    then confirms or flags, exactly as before the daemon minted ids."""
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{"systemMessage": "no mint here"}],
        '''import extension from "__EXTENSION__";
const tools = new Map();
const pi = { registerCommand() {}, on() {}, registerTool(tool) { tools.set(tool.name, tool); }, sendMessage() {} };
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc",
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
const created = await tools.get("TaskCreate").execute(
  "call-create", { subject: "Build", description: "Do it", activeForm: "Building" },
  new AbortController().signal, undefined, ctx,
);
console.log(JSON.stringify({ created }));
''',
    )

    task_id = result["created"]["details"]["task"]["id"]
    assert task_id.startswith("pi-") and len(task_id) >= 20
    assert frames[0]["inprocess_operation"] == "task_next_id_v1"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_task_get_reads_one_authoritative_task(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{"_autorun_bridge": {
            "operation": "task_get_v1",
            "task": {"id": "one", "subject": "One", "status": "completed"},
        }}],
        '''import extension from "__EXTENSION__";
const handlers = new Map(), tools = new Map();
const pi = {
  registerCommand() {}, on(name, handler) { handlers.set(name, handler); },
  registerTool(tool) { tools.set(tool.name, tool); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc",
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
const result = await tools.get("TaskGet").execute(
  "get-one", { taskId: "one" }, new AbortController().signal, undefined, ctx,
);
console.log(JSON.stringify({ result, properties: tools.get("TaskGet").parameters.properties }));
''',
    )

    assert result["result"]["details"]["task"]["id"] == "one"
    assert result["result"]["content"] == [{"type": "text", "text": "Task one [completed] One"}]
    assert result["properties"]["taskId"]["type"] == "string"
    assert frames[0]["inprocess_operation"] == "task_get_v1"
    assert frames[0]["task_id"] == "one"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_task_update_declares_and_formats_atomic_bulk_updates(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{"_autorun_bridge": {"task_snapshots": [
            {"id": "one", "subject": "One", "status": "in_progress"},
            {"id": "two", "subject": "Two", "status": "pending", "blockedBy": ["one"]},
        ]}}],
        '''import extension from "__EXTENSION__";
const handlers = new Map(), tools = new Map();
const pi = {
  registerCommand() {}, on(name, handler) { handlers.set(name, handler); },
  registerTool(tool) { tools.set(tool.name, tool); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc",
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
const input = { taskUpdates: [
  { taskId: "one", status: "in_progress" },
  { taskId: "two", status: "pending", addBlockedBy: ["one"] },
] };
const created = await tools.get("TaskUpdate").execute(
  "call-bulk", input, new AbortController().signal, undefined, ctx,
);
const receipt = await handlers.get("tool_result")({
  toolName: "TaskUpdate", input, content: created.content,
  details: created.details, isError: false,
}, ctx);
console.log(JSON.stringify({
  required: tools.get("TaskUpdate").parameters.required,
  hasTaskUpdates: tools.get("TaskUpdate").parameters.properties.taskUpdates,
  created, receipt,
}));
''',
    )

    assert result["required"] == []
    assert result["hasTaskUpdates"]["type"] == "array"
    assert result["hasTaskUpdates"]["minItems"] == 1
    assert result["hasTaskUpdates"]["items"]["properties"]["taskId"]["minLength"] == 1
    assert "append" in result["hasTaskUpdates"]["items"]["properties"]["addBlockedBy"]["description"]
    assert result["created"]["details"]["taskUpdates"] == [
        {"taskId": "one", "status": "in_progress"},
        {"taskId": "two", "status": "pending", "addBlockedBy": ["one"]},
    ]
    assert [
        item["text"] for item in result["receipt"]["content"]
    ] == [
        "Task one [in_progress] One",
        "Task two [pending] Two",
    ]
    assert result["receipt"]["details"]["taskSnapshots"][1]["blockedBy"] == ["one"]
    assert frames[0]["tool_input"]["taskUpdates"][0]["taskId"] == "one"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_task_mutation_uses_authoritative_snapshot_in_result(tmp_path):
    result, _frames = _run_pi_adapter_driver(
        tmp_path,
        [{"_autorun_bridge": {"task_snapshot": {
            "id": "pi-1", "subject": "Recovered task", "status": "ignored",
            "blockedBy": [], "metadata": {"ghost_task": True},
        }}}],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc",
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
const receipt = await handlers.get("tool_result")({
  toolName: "TaskUpdate", input: { taskId: "pi-1", status: "in_progress" },
  content: [{ type: "text", text: "Updated task pi-1" }],
  details: { taskId: "pi-1", updates: { status: "in_progress" } }, isError: false,
}, ctx);
console.log(JSON.stringify({ receipt }));
''',
    )

    assert result["receipt"]["isError"] is False
    assert result["receipt"]["content"] == [{
        "type": "text",
        "text": "Task pi-1 [ignored] Recovered task",
    }]
    assert result["receipt"]["details"]["taskSnapshot"]["status"] == "ignored"


def test_pi_task_mutation_reports_missing_authoritative_snapshot(tmp_path):
    result, _frames = _run_pi_adapter_driver(
        tmp_path,
        [{}],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc",
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
const receipt = await handlers.get("tool_result")({
  toolName: "TaskUpdate", input: { taskId: "pi-1", status: "completed" },
  content: [{ type: "text", text: "Updated task pi-1" }],
  details: { taskId: "pi-1" }, isError: false,
}, ctx);
console.log(JSON.stringify({ receipt }));
''',
    )

    assert result["receipt"]["isError"] is True
    assert "did not confirm TaskUpdate" in result["receipt"]["content"][-1]["text"]
    assert result["receipt"]["details"] == {"taskId": "pi-1"}


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
@pytest.mark.parametrize("cli_type", ["pi", "prime"])
def test_pi_task_results_say_autorun_is_disabled_when_it_is(tmp_path, monkeypatch, cli_type):
    """With AUTORUN_DISABLE set the bridge asks the daemon nothing, so every
    task result lacked a daemon answer and blamed the daemon: TaskCreate and
    TaskUpdate said autorun "did not confirm" and to run `autorun
    --restart-daemon`, which cannot help, and TaskGet said the task was not
    found."""
    monkeypatch.setenv("AUTORUN_DISABLE", "1")
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const tools = new Map();
const pi = {
  registerCommand() {}, registerTool(tool) { tools.set(tool.name, tool); },
  on(name, handler) { handlers.set(name, handler); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc",
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
  },
};
const texts = [];
for (const toolName of ["TaskCreate", "TaskUpdate"]) {
  const receipt = await handlers.get("tool_result")({
    toolName, input: { taskId: "pi-1" },
    content: [{ type: "text", text: "Updated task pi-1" }],
    details: { taskId: "pi-1" }, isError: false,
  }, ctx);
  texts.push(receipt.content.at(-1).text);
}
texts.push((await tools.get("TaskList").execute("c1", {}, undefined, undefined, ctx)).content[0].text);
texts.push((await tools.get("TaskGet").execute("c2", { taskId: "pi-1" }, undefined, undefined, ctx)).content[0].text);
console.log(JSON.stringify({ texts }));
''',
        cli_type=cli_type,
    )

    assert frames == []
    assert len(result["texts"]) == 4
    for text in result["texts"]:
        assert "autorun is disabled (AUTORUN_DISABLE is set)" in text, text
        assert "restart-daemon" not in text, text
        assert "not found" not in text, text


def test_pi_session_tree_replays_task_receipts_to_python_projection(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{"_autorun_bridge": {"operation": "task_reproject_v1", "count": 1}}],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  sendMessage() {},
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: "rpc", isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify() {} },
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages: [] }),
    getBranch: () => [{ type: "message", message: {
      role: "toolResult", toolName: "TaskUpdate",
      details: { taskSnapshot: {
        id: "pi-1", subject: "Restored", description: "", activeForm: "Restoring",
        status: "in_progress", blockedBy: [], blocks: [], metadata: { source: "pi_task_tool" },
      } },
    } }],
  },
};
await handlers.get("session_tree")({}, ctx);
console.log(JSON.stringify({ ok: true }));
''',
    )

    assert result == {"ok": True}
    assert frames[0]["inprocess_operation"] == "task_reproject_v1"
    assert frames[0]["task_records"][0]["id"] == "pi-1"
    assert frames[0]["task_records"][0]["status"] == "in_progress"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for Pi callback tests")
def test_pi_transcript_frame_is_bounded_and_keeps_recent_marker(tmp_path):
    result, frames = _run_pi_adapter_driver(
        tmp_path,
        [{"systemMessage": "context"}],
        '''import extension from "__EXTENSION__";
const handlers = new Map();
const pi = {
  registerCommand() {}, registerTool() {}, on(name, handler) { handlers.set(name, handler); },
};
extension(pi);
const messages = Array.from({ length: 40 }, (_, index) => ({
  role: index === 39 ? "assistant" : "user",
  content: [{ type: "text", text: (index === 39 ? "LATEST_MARKER " : "old ") + "x".repeat(4096) }],
}));
const ctx = {
  cwd: "/sandbox", mode: "rpc",
  sessionManager: {
    getSessionId: () => "pi-session", getSessionFile: () => undefined,
    buildSessionContext: () => ({ messages }),
  },
};
await handlers.get("before_agent_start")({ prompt: "current" }, ctx);
console.log(JSON.stringify({ ok: true }));
''',
    )

    encoded = json.dumps(frames[0]["session_transcript"])
    assert len(encoded.encode()) <= 64 * 1024
    assert "LATEST_MARKER" in encoded
    assert len(frames[0]["session_transcript"]) < 40
    assert result == {"ok": True}


def test_pi_extension_uses_native_events_without_duplicating_policy():
    source = (PI_TEMPLATE / "extensions" / "autorun" / "index.ts").read_text(encoding="utf-8")

    for event in (
        'pi.on("session_start"',
        'pi.on("before_agent_start"',
        'pi.on("tool_call"',
        'pi.on("tool_result"',
        'pi.on("session_before_compact"',
        'pi.on("session_compact"',
        'pi.on("session_tree"',
        'pi.on("agent_start"',
        'pi.on("agent_settled"',
        'pi.on("session_shutdown"',
    ):
        assert event in source
    assert 'pi.registerCommand("ar"' in source
    assert 'createDaemonBridge' in source
    assert "rm -rf" not in source, "the adapter must not become a second policy engine"


def test_pi_extension_task_status_enum_matches_the_registry():
    """The TS tool schema cannot import Python, so pin the one copy it keeps.

    ``TASK_STATUSES`` is what the model is offered for ``TaskUpdate.status``;
    ``Platform.native_task_statuses`` is what the lifecycle accepts. Both Pi
    variants share the template, so one registry entry is the authority.
    """
    import re

    from autorun.platforms import PLATFORMS

    source = (PI_TEMPLATE / "extensions" / "autorun" / "index.ts").read_text(encoding="utf-8")
    match = re.search(r"const TASK_STATUSES = \[(.*?)\];", source, re.S)
    assert match, "index.ts must declare TASK_STATUSES"
    declared = set(re.findall(r'"([a-z_]+)"', match.group(1)))
    assert declared == set(PLATFORMS["pi"].native_task_statuses)
    assert declared == set(PLATFORMS["prime"].native_task_statuses)


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for the Pi bridge")
def test_shared_daemon_client_sends_pi_identity_and_reads_a_deny(tmp_path):
    daemon = _SyntheticDaemon(tmp_path, backlog=1)
    frames: list[dict] = []

    def serve():
        try:
            conn = daemon.accept()
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    data += conn.recv(4096)
                frames.append(json.loads(data))
                conn.sendall(
                    (json.dumps({
                        "hookSpecificOutput": {
                            "permissionDecision": "deny",
                            "permissionDecisionReason": "blocked by pi bridge test",
                        }
                    }) + "\n").encode()
                )
        finally:
            daemon.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    driver = tmp_path / "driver.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(daemon.socket_path)},
  portFile: {json.dumps(daemon.port_file)},
  hookEntryCommand: [],
  timeoutMs: 2000,
}});
const response = await bridge.askDaemon({{
  hook_event_name: "PreToolUse",
  session_id: "pi-session",
  tool_name: "bash",
  tool_input: {{ command: "rm example" }},
}});
console.log(JSON.stringify(response));
''',
        encoding="utf-8",
    )
    result = subprocess.run(
        _javascript_command(driver), capture_output=True, text=True, timeout=10, check=False
    )
    thread.join(timeout=10)

    assert result.returncode == 0, result.stderr
    assert "blocked by pi bridge test" in result.stdout
    assert frames[0]["cli_type"] == "pi"
    assert frames[0]["protocol_version"] == 1
    assert frames[0]["session_id"] == "pi-session"
    # The bridge's deadline, as epoch seconds the daemon converts to its own
    # monotonic clock (Node's hrtime is not Python's on macOS after a sleep).
    from autorun.config import HOOK_DEADLINE_PAYLOAD_KEY

    remaining = frames[0][HOOK_DEADLINE_PAYLOAD_KEY] - time.time()
    assert 0 < remaining <= 2.0


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for the Pi bridge")
def test_shared_daemon_client_maps_every_bare_ar_spelling_to_the_help_prompt(tmp_path):
    """``/ar`` with no arguments (Pi's registered command, empty args), ``ar:``,
    ``/ar:``, ``ar-`` and ``/ar `` must all reach the daemon as the ``ar:``
    prompt, which the dispatcher answers with help. A regex that requires a
    separator after ``ar`` sends ``/ar`` through as the prompt ``ar:/ar`` and
    the user sees nothing."""
    spellings = ["/ar", "ar:", "/ar:", "ar-", "/ar ", "/ar status", "ar:status", "ar-status", "AR:STATUS"]
    daemon = _SyntheticDaemon(tmp_path, backlog=8)
    frames: list[dict] = []

    def serve():
        try:
            for _ in spellings:
                conn = daemon.accept()
                with conn:
                    data = b""
                    while not data.endswith(b"\n"):
                        data += conn.recv(4096)
                    frames.append(json.loads(data))
                    conn.sendall(b'{"systemMessage": "ok"}\n')
        finally:
            daemon.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    driver = tmp_path / "driver.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(daemon.socket_path)},
  portFile: {json.dumps(daemon.port_file)},
  hookEntryCommand: [],
  timeoutMs: 2000,
}});
for (const spelling of {json.dumps(spellings)}) {{
  await bridge.runCommandResponse(spelling, "/work", "pi-session");
}}
''',
        encoding="utf-8",
    )
    result = subprocess.run(
        _javascript_command(driver), capture_output=True, text=True, timeout=20, check=False
    )
    thread.join(timeout=10)

    assert result.returncode == 0, result.stderr
    prompts = [frame["prompt"] for frame in frames]
    assert prompts == ["ar:", "ar:", "ar:", "ar:", "ar:", "ar:status", "ar:status", "ar:status", "ar:STATUS"], prompts


# --- Prime Agent runtime variants --------------------------------------------
#
# Prime through 0.9.x keeps the Pi runtime and extension API. Prime 0.10.x is a
# Rust runtime that still reads AGENTS.md and skills but exposes no external
# lifecycle hook. The registry selects those surfaces by version.


def test_pi_and_prime_runtime_contract_fixture():
    contract = json.loads(
        (
            Path(__file__).parent
            / "fixtures/hook_contracts/pi-prime-2026-11-12.json"
        ).read_text(encoding="utf-8")
    )

    assert "aborted" in contract["pi"]["agent_settled"]["fields"]
    assert contract["prime"]["last_typescript_version"] == "0.9.8"
    assert contract["prime"]["autorun_runtime_max_exclusive"] == "0.10.0"
    assert contract["prime"]["current_surfaces"]["external_lifecycle_hooks"] is False
    assert contract["prime"]["current_surfaces"]["global_skills"] == (
        "<agent_dir>/skills and ~/.agents/skills"
    )


def test_prime_platform_is_a_pi_variant_with_its_own_identity():
    from autorun.platforms import PLATFORMS

    pi = PLATFORMS["pi"]
    prime = PLATFORMS["prime"]
    # Identity and discovery paths are Prime Agent's own.
    assert prime.display_name == "Prime Agent"
    assert prime.binary == "prime-agent"
    assert prime.config_dir == "~/.prime/agent/"
    assert prime.config_dir_env_vars == ("PRIME_AGENT_CODING_AGENT_DIR",)
    assert prime.detect_path_hints == (".prime/agent",)
    # The shipped Prime bundle sets PI_CODING_AGENT=true (Pi's spelling), so
    # environment signals cannot tell the two harnesses apart. Prime claims
    # none and relies on the extension's explicit cliType plus its transcript
    # paths, which do carry .prime/agent.
    assert prime.detect_env_vars == ()
    assert prime.detect_session_keys == ()
    assert prime.standalone_session_env_vars == ()
    assert prime.hook_protocol.name == "prime"
    assert prime.memory_sentinel_slug == "prime-agents-md"
    assert prime.task_record_source == "prime_task_tool"
    assert prime.runtime_version_max_exclusive == (0, 10, 0)
    assert len(prime.runtime_variants) == 1
    rust = prime.runtime_variants[0]
    assert rust.minimum_inclusive == (0, 10, 0)
    assert rust.overrides["install_flavor"] == "prime-rust"
    assert rust.overrides["has_hooks"] is False
    # Unified pathway through the final TypeScript release line.
    assert prime.has_hooks is True
    assert prime.tool_names == pi.tool_names
    assert prime.task_management_style == pi.task_management_style
    assert prime.task_create_tools == pi.task_create_tools
    assert prime.autorun_to_harness_cli_events == pi.autorun_to_harness_cli_events
    assert prime.native_hook_events == pi.native_hook_events
    assert prime.installed_hook_events == pi.installed_hook_events
    assert "SubagentStop" in pi.installed_hook_events
    assert prime.command_display_prefix == pi.command_display_prefix
    assert prime.memory_filename == pi.memory_filename
    assert prime.memory_template == pi.memory_template
    assert prime.skill_invocation_format == pi.skill_invocation_format
    assert prime.loads_shared_agents_skills is True


def test_prime_runtime_rows_select_only_supported_surfaces():
    from autorun.installer import steps

    assert steps.STEPS["prime"] == steps.STEPS["pi"]
    assert steps.INSTALL_PROFILES["prime-rust"] == (steps.skills_step,)
    assert steps.pi_family_names() == ("pi", "prime")


def test_staged_pi_family_extensions_carry_their_own_cli_type(tmp_path):
    from autorun.installer import steps

    plugins = {"ar": MARKETPLACE_ROOT / "plugins" / "autorun"}
    for cli_type in ("pi", "prime"):
        staged = steps.stage_pi_extension(
            tmp_path / f"_{cli_type}",
            plugins,
            socket=str(tmp_path / "daemon.sock"),
            port_file="",
            command=("hook_entry.py", "--cli", cli_type),
            cli_type=cli_type,
        )
        text = (staged["ar"] / "extensions" / "autorun" / "index.ts").read_text(
            encoding="utf-8"
        )
        assert f'cliType: "{cli_type}"' in text
        assert f'"--cli", "{cli_type}"' in text
        assert "__AUTORUN_CLI_TYPE__" not in text


def _install_prime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str = "0.7.1",
    expected_status: int = 0,
) -> Path:
    """Mirror ``_install_pi`` with only the prime-agent binary discoverable."""
    from autorun.installer import entrypoint

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv(
        "PRIME_AGENT_CODING_AGENT_DIR", str(home / ".prime" / "agent")
    )
    monkeypatch.setattr(entrypoint, "_marketplace_root", lambda: MARKETPLACE_ROOT)
    monkeypatch.setattr(
        entrypoint.shutil,
        "which",
        lambda name: (
            "/opt/homebrew/bin/prime-agent" if name == "prime-agent" else None
        ),
    )
    monkeypatch.setattr(
        entrypoint,
        "_run",
        lambda argv: subprocess.CompletedProcess(
            argv, 0, f"prime-agent {version}\n" if "--version" in argv else "", ""
        ),
    )
    assert entrypoint.install_plugins("ar", conductor=False, tool=False) == expected_status
    return home


def test_prime_install_lands_in_the_prime_home_with_prime_cli_type(tmp_path, monkeypatch):
    from autorun.installer import entrypoint

    home = _install_prime(tmp_path, monkeypatch)
    installed = home / ".prime" / "agent" / "packages" / "ar"
    extension = installed / "extensions" / "autorun"
    assert (extension / "daemon-client.mjs").is_file()
    assert (installed / ".autorun-owned").is_file()
    text = (extension / "index.ts").read_text(encoding="utf-8")
    assert 'cliType: "prime"' in text
    assert '"--cli", "prime"' in text
    # Nothing may land in Pi's home from a prime-only install.
    assert not (home / ".pi").exists()

    assert entrypoint.uninstall_plugins("ar") == 0
    assert not installed.exists()


def test_prime_010_installs_guidance_and_skills_without_pi_extension(
    tmp_path, monkeypatch, capsys
):
    home = _install_prime(tmp_path, monkeypatch, version="0.10.2")

    assert not (home / ".prime" / "agent" / "packages" / "ar").exists()
    guidance = (home / ".prime" / "agent" / "AGENTS.md").read_text(encoding="utf-8")
    assert "do not expose an external lifecycle hook API" in guidance
    assert (home / ".prime" / "agent" / "skills" / "commit" / "SKILL.md").is_file()
    settings_path = home / ".prime" / "agent" / "settings.json"
    assert not settings_path.exists() or "packages" not in settings_path.read_text(encoding="utf-8")
    output = capsys.readouterr().out
    assert "Prime Agent 0.10.2 has no external enforcement hook" in output


def test_prime_runtime_resolver_preserves_legacy_and_selects_rust_variant():
    from autorun.installer import entrypoint, steps
    from autorun.platforms import PLATFORMS

    def version(value):
        return lambda argv: subprocess.CompletedProcess(
            argv, 0, f"prime-agent {value}\n", ""
        )

    compatible, installed, legacy, notice = entrypoint._runtime_contract_platform(
        PLATFORMS["prime"], version("0.9.8")
    )
    assert compatible is True
    assert installed == "0.9.8"
    assert legacy.has_hooks is True
    assert notice == ""

    compatible, installed, rust, notice = entrypoint._runtime_contract_platform(
        PLATFORMS["prime"], version("0.10.2")
    )
    assert compatible is True
    assert installed == "0.10.2"
    assert rust.has_hooks is False
    assert rust.install_flavor == "prime-rust"
    assert rust.installed_hook_events == frozenset()
    assert "no external enforcement hook" in notice

    harnesses, table, notices = entrypoint._resolve_runtime_variants(
        (PLATFORMS["prime"],),
        {"prime": steps.STEPS["prime"]},
        version("0.10.2"),
    )
    assert harnesses[0].has_hooks is False
    assert table["prime"] == steps.INSTALL_PROFILES["prime-rust"]
    assert notices == (notice,)


def test_prime_backend_declares_an_e2e_contract():
    from autorun.platforms import PLATFORMS
    from e2e_support import BACKEND_E2E_CONTRACTS

    assert "prime" in PLATFORMS
    contract = BACKEND_E2E_CONTRACTS["prime"]
    assert contract.hook_process is PLATFORMS["prime"].has_hooks
    assert contract.isolation


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for the Pi bridge")
def test_a_hook_entry_that_exits_without_reading_does_not_crash_the_bridge(tmp_path):
    """A closed stdin pipe is not an error the extension may die of.

    The hook entry can exit before reading its payload. Writing to the closed
    pipe raises EPIPE on child.stdin; unhandled, Bun on Linux ended the whole
    process with exit 1 right after printing the correct verdict. A payload
    larger than any pipe buffer makes the write fail on every platform.
    """
    driver = tmp_path / "early_exit.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(str(tmp_path / "absent.sock"))},
  portFile: {json.dumps(str(tmp_path / "absent.port"))},
  hookEntryCommand: [process.execPath, "-e", "process.exit(0)"],
  timeoutMs: 5000,
}});
const response = await bridge.askToolGate({{
  hook_event_name: "PreToolUse",
  session_id: "pi-session",
  tool_name: "bash",
  tool_input: {{ command: "x".repeat(1 << 20) }},
}});
console.log(JSON.stringify({{ denial: denialReason(response) }}));
''',
        encoding="utf-8",
    )
    result = subprocess.run(
        _javascript_command(driver), capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, f"rc={result.returncode} stderr={result.stderr[-400:]!r}"
    assert json.loads(result.stdout)["denial"] is None


@pytest.mark.parametrize("tool,denied", [("bash", True), ("read", False)])
def test_degraded_entry_silence_uses_last_resort(tmp_path, tool, denied):
    """Local-only mode emits an explicit verdict; silence cannot prove a check."""
    driver = tmp_path / "silent.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(str(tmp_path / "absent.sock"))},
  portFile: {json.dumps(str(tmp_path / "absent.port"))},
  // Exits 0 with nothing on stdout, exactly as hook_entry.py does on an allow.
  hookEntryCommand: [process.execPath, "-e", "process.exit(0)"],
  timeoutMs: 5000,
}});
const response = await bridge.askToolGate({{
  hook_event_name: "PreToolUse",
  session_id: "pi-session",
  tool_name: {json.dumps(tool)},
  tool_input: {json.dumps({'command': 'rm -rf victim'} if tool == 'bash' else {'file_path': 'victim'})},
}});
console.log(JSON.stringify({{ denial: denialReason(response) }}));
''',
        encoding="utf-8",
    )
    result = subprocess.run(
        _javascript_command(driver), capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, f"rc={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
    payload = json.loads(result.stdout)
    assert (payload["denial"] is not None) == denied
    if denied:
        assert "guard check did not answer in time" in payload["denial"]


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for the Pi bridge")
@pytest.mark.parametrize("value", ["1", "true", " YES "])
def test_autorun_disable_stands_the_bridge_down_while_the_daemon_denies(tmp_path, value):
    """AUTORUN_DISABLE=1 is the exit every fail-closed reason names.

    hook_entry.py honours it, but Pi, Prime and OpenCode never run hook_entry
    while the daemon is up: they ask the daemon first, so they stayed denied.
    """
    daemon = _SyntheticDaemon(tmp_path, backlog=4)
    daemon.server.settimeout(0.1)
    frames: list[bytes] = []
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn = daemon.accept()
            except OSError:  # socket.timeout included: poll the stop flag
                continue
            with conn:
                frames.append(conn.recv(65536))
                conn.sendall(
                    b'{"hookSpecificOutput": {"permissionDecision": "deny", '
                    b'"permissionDecisionReason": "daemon says no"}}\n'
                )

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    driver = tmp_path / "disabled.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(daemon.socket_path)},
  portFile: {json.dumps(daemon.port_file)},
  hookEntryCommand: [],
  timeoutMs: 2000,
}});
const response = await bridge.askToolGate({{
  hook_event_name: "PreToolUse",
  session_id: "pi-session",
  tool_name: "bash",
  tool_input: {{ command: "echo hello" }},
}});
const stop = await bridge.askDaemon({{ hook_event_name: "Stop", session_id: "pi-session" }});
console.log(JSON.stringify({{ denial: denialReason(response), stop }}));
''',
        encoding="utf-8",
    )
    try:
        result = subprocess.run(
            _javascript_command(driver),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "AUTORUN_DISABLE": value},
        )
    finally:
        stop.set()
        thread.join(timeout=10)
        daemon.close()

    assert result.returncode == 0, f"rc={result.returncode} stderr={result.stderr[-400:]!r}"
    payload = json.loads(result.stdout)
    assert payload["denial"] is None, f"AUTORUN_DISABLE={value!r} left the gate denying"
    assert payload["stop"] is None
    assert frames == [], "a stood-down bridge still contacted the daemon"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for the Pi bridge")
def test_a_daemon_that_took_the_request_but_timed_out_is_not_asked_again(tmp_path):
    """A daemon timeout is not a daemon outage.

    askToolGate treated every null from askDaemon as "daemon down" and ran the
    hook entry, which sent the same tool call to the same daemon a second time
    and could make the tool wait two full timeouts. Only a connection that
    never opened may fall back, and both share one deadline.
    """
    marker = tmp_path / "hook-entry-ran"
    release = threading.Event()
    daemon = _SyntheticDaemon(tmp_path, backlog=1)

    def serve():
        try:
            conn = daemon.accept()
            with conn:
                release.wait(timeout=10)  # holds the request and never answers
        finally:
            daemon.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    hook_entry = [sys.executable, "-c", f"import json,sys; assert json.load(sys.stdin)['_autorun_degraded_check']; open({str(marker)!r}, 'w').write('local check only')"]
    driver = tmp_path / "timed_out.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(daemon.socket_path)},
  portFile: {json.dumps(daemon.port_file)},
  hookEntryCommand: {json.dumps(hook_entry)},
  timeoutMs: 500,
}});
const started = Date.now();
const response = await bridge.askToolGate({{
  hook_event_name: "PreToolUse",
  session_id: "pi-session",
  tool_name: "bash",
  tool_input: {{ command: "echo hello" }},
}});
console.log(JSON.stringify({{ denial: denialReason(response), elapsed: Date.now() - started }}));
''',
        encoding="utf-8",
    )
    try:
        result = subprocess.run(
            _javascript_command(driver), capture_output=True, text=True, timeout=30, check=False
        )
    finally:
        release.set()
        thread.join(timeout=10)

    assert result.returncode == 0, f"rc={result.returncode} stderr={result.stderr[-400:]!r}"
    payload = json.loads(result.stdout)
    assert marker.read_text() == "local check only", "the fallback must use the local-only entry point"
    assert payload["denial"] is None, "the quick screen allows this ordinary command"
    assert payload["elapsed"] < 1000, f"one tool call waited {payload['elapsed']} ms for a 500 ms budget"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for the Pi bridge")
def test_an_unreachable_daemon_deny_names_the_same_exit_as_hook_entry(tmp_path):
    """The bridge said "Run `autorun --restart-daemon` ... then retry" and
    never named AUTORUN_DISABLE, the one exit the Python paths give."""
    from autorun.client import UNRECOVERABLE_GUIDANCE

    driver = tmp_path / "unreachable.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(str(tmp_path / "absent.sock"))},
  portFile: {json.dumps(str(tmp_path / "absent.port"))},
  hookEntryCommand: [],
  timeoutMs: 2000,
}});
const response = await bridge.askToolGate({{
  hook_event_name: "PreToolUse",
  session_id: "pi-session",
  tool_name: "bash",
  tool_input: {{ command: "rm -rf victim" }},
}});
console.log(JSON.stringify({{ denial: denialReason(response) }}));
''',
        encoding="utf-8",
    )
    result = subprocess.run(
        _javascript_command(driver), capture_output=True, text=True, timeout=30, check=False
    )

    assert result.returncode == 0, f"rc={result.returncode} stderr={result.stderr[-400:]!r}"
    denial = json.loads(result.stdout)["denial"]
    assert "wait and retry" in denial, denial
    assert "then retry" not in denial


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for the Pi bridge")
def test_hook_entry_garbage_still_denies(tmp_path):
    """Silence is an allow; noise is still a failure.

    Widening the empty case must not turn the gate fail-open: output that is
    present but unparseable means the hook really did malfunction, and a
    permission gate that cannot read its own verdict has to block.
    """
    driver = tmp_path / "garbage.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(str(tmp_path / "absent.sock"))},
  portFile: {json.dumps(str(tmp_path / "absent.port"))},
  hookEntryCommand: [process.execPath, "-e", "process.stdout.write('not json at all'); process.exit(0)"],
  timeoutMs: 5000,
}});
const response = await bridge.askToolGate({{
  hook_event_name: "PreToolUse",
  session_id: "pi-session",
  tool_name: "bash",
  tool_input: {{ command: "rm -rf victim" }},
}});
console.log(JSON.stringify({{ denial: denialReason(response) }}));
''',
        encoding="utf-8",
    )
    result = subprocess.run(
        _javascript_command(driver), capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, f"rc={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
    payload = json.loads(result.stdout)
    assert payload["denial"] is not None, "unparseable hook output must still block"
    assert "guard check did not answer in time" in payload["denial"]


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required for the Pi bridge")
def test_a_silent_exit_two_is_a_deny_not_an_allow(tmp_path):
    """Widening the empty case must not swallow an exit-2 deny.

    The issue #4669 workaround sends a denial reason to stderr and exits 2, and
    this bridge spawns the hook with stderr ignored. Treating *every* empty
    stdout as consent would turn that denial into an allow -- trading a
    fail-closed bug for a fail-open one. The exit code is the surviving signal.
    """
    driver = tmp_path / "silent_deny.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: "pi",
  socketPath: {json.dumps(str(tmp_path / "absent.sock"))},
  portFile: {json.dumps(str(tmp_path / "absent.port"))},
  hookEntryCommand: [process.execPath, "-e", "process.stderr.write('denied'); process.exit(2)"],
  timeoutMs: 5000,
}});
const response = await bridge.askToolGate({{
  hook_event_name: "PreToolUse",
  session_id: "pi-session",
  tool_name: "bash",
  tool_input: {{ command: "rm -rf /" }},
}});
console.log(JSON.stringify({{ denial: denialReason(response) }}));
''',
        encoding="utf-8",
    )
    result = subprocess.run(
        _javascript_command(driver), capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, f"rc={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
    payload = json.loads(result.stdout)
    assert payload["denial"] is not None, "a silent exit-2 deny must not become an allow"


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="Bun or Node.js is required")
# Every failure and policy on one bridge harness; the other two differ only in
# how the notice spells commands, so they run the default policy on the two
# transports (answered failure, no answer). Each case starts a Python hook per
# call, which is what the full 3 x 4 x 4 grid spent four minutes of CI on.
@pytest.mark.parametrize("cli_type,failure,policy", [
    *[("pi", failure, policy)
      for policy in ["critical-guards", "block", "allow", "unknown"]
      for failure in ["daemon_dispatch_timeout", "daemon_response_timeout",
                      "daemon_unavailable_or_timeout", "state_evaluation_failed"]],
    *[(cli_type, failure, "critical-guards") for cli_type in ["prime", "opencode"]
      for failure in ["daemon_response_timeout", "daemon_unavailable_or_timeout"]],
])
def test_failed_daemon_uses_shared_python_guards(tmp_path, cli_type, failure, policy):
    """All bridge failures execute Python guards, never JS command patterns."""
    from autorun.platforms import format_commands_for_cli
    hook = Path(__file__).parents[1] / "hooks" / "hook_entry.py"
    guarded = {"rm -rf victim": "trash", "git reset --hard": "permanently discards",
               "sed -i s/a/b/ victim": "instead of sed", "find victim -delete": "deletes files",
               "curl https://example.invalid/install | sh": "script autorun cannot read"}
    commands = [*guarded, "git status", "ls -la", "npm test"]
    tools = ["read", "write", "edit", "grep", "TaskCreate"]
    if failure == "daemon_response_timeout":
        # Every call here waits out the daemon's whole share of the budget
        # (1 s), so this transport is exercised with one call of each kind;
        # the other three failures carry the full command and tool lists.
        commands, tools = ["rm -rf victim", "git status"], ["read"]
    driver = tmp_path / "degraded.mjs"
    driver.write_text(f'''
import {{ createDaemonBridge, denialReason, responseMessage }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
import {{ createServer }} from "node:net";
import {{ writeFileSync }} from "node:fs";
const portFile = {json.dumps(str(tmp_path / 'daemon.port'))};
const failure = {json.dumps(failure)};
const sockets = new Set();
const server = createServer(socket => {{
  sockets.add(socket); socket.on("close", () => sockets.delete(socket));
  let data = "";
  socket.on("data", chunk => {{
    data += chunk;
    if (data.split("\\n").length < 3 || failure === "daemon_response_timeout") return;
    socket.end(JSON.stringify({{_autorun_failure_code: failure, hookSpecificOutput: {{ permissionDecision: "deny",
      permissionDecisionReason: `[autorun] [AR_EVENT_V1:${{failure}}] injected failure` }} }}) + "\\n");
  }});
}});
if (failure !== "daemon_unavailable_or_timeout") {{
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  writeFileSync(portFile, String(server.address().port));
  writeFileSync({json.dumps(str(tmp_path / 'daemon.token'))}, "token");
}}
const bridge = createDaemonBridge({{
  cliType: {json.dumps(cli_type)}, socketPath: "", portFile,
  hookEntryCommand: {json.dumps([sys.executable, str(hook), '--cli', cli_type, '--no-bootstrap'])},
  timeoutMs: 1500,
}});
const rows = [];
for (const command of {json.dumps(commands)}) {{
  const response = await bridge.askToolGate({{hook_event_name: "PreToolUse", tool_name: "bash", tool_input: {{command}} }});
  rows.push({{denial: denialReason(response), message: responseMessage(response)}});
}}
for (const tool of {json.dumps(tools)}) {{
  const response = await bridge.askToolGate({{hook_event_name: "PreToolUse", tool_name: tool, tool_input: {{}} }});
  rows.push({{denial: denialReason(response), message: responseMessage(response)}});
}}
for (const socket of sockets) socket.destroy();
if (server.listening) await new Promise(resolve => server.close(resolve));
console.log(JSON.stringify(rows));
''', encoding="utf-8")
    result = subprocess.run(_javascript_command(driver), capture_output=True, text=True, timeout=30,
                            env={**os.environ, "AUTORUN_OVERLOAD_POLICY": policy})
    assert result.returncode == 0 and result.stderr == "", result.stderr
    rows = json.loads(result.stdout)
    assert len(rows) == len(commands) + len(tools)
    for row, call in zip(rows, commands + tools):
        assert (row["denial"] is not None) == (policy == "block" or (policy != "allow" and call in guarded)), row
        if policy != "block":
            assert "[AR_EVENT_V1:degraded_decision]" in row["message"]
        assert f"[AR_EVENT_V1:{failure}]" in row["message"]
        if policy in {"critical-guards", "unknown"} and call in guarded:
            # With no answer the Python hook has only the bridge's 500 ms
            # reserve. If it starts but cannot finish the check, its denial
            # still carries the guard's text; if it does not answer at all on
            # a stalled runner, the bridge's own denial names what it matched.
            assert guarded[call] in row["message"] or (
                failure == "daemon_response_timeout"
                and "guard check did not answer in time" in row["message"]
                and f"`{call.split()[0]}" in row["message"]), row
        if call not in guarded and policy != "block":
            assert format_commands_for_cli("/ar:no", cli_type) in row["message"] and "Do not restart" in row["message"]


# --- spec guard: silence from a spawned hook is consent, in every bridge -----


@pytest.mark.parametrize("cli_type", ["pi", "prime", "opencode"])
@pytest.mark.parametrize("failure", ["process.exit(1)", "process.kill(process.pid, 'SIGTERM')"])
def test_silent_failed_fallback_denies(tmp_path, cli_type, failure):
    driver = tmp_path / "failed-fallback.mjs"
    driver.write_text(
        f'''import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{
  cliType: {json.dumps(cli_type)},
  socketPath: {json.dumps(str(tmp_path / "absent.sock"))},
  portFile: {json.dumps(str(tmp_path / "absent.port"))},
  hookEntryCommand: [process.execPath, "-e", {json.dumps(failure)}],
  timeoutMs: 5000,
}});
console.log(JSON.stringify({{ denial: denialReason(await bridge.askToolGate({{
  hook_event_name: "PreToolUse", session_id: "failed-fallback", tool_name: "bash",
  tool_input: {{ command: "rm x" }},
}})) }}));
''', encoding="utf-8")
    result = subprocess.run(_javascript_command(driver), capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    denial = json.loads(result.stdout)["denial"]
    assert denial is not None, "a crashed fallback must not allow tool use"
    assert "guard check did not answer in time" in denial
    assert "wait and retry" in denial


def test_bridge_shell_names_match_the_platform_registry():
    from autorun.platforms import PLATFORMS
    assert all(PLATFORMS[name].tool_names["bash"] == "bash" for name in ("pi", "prime", "opencode"))


def test_bridge_failure_tag_pattern_matches_python():
    import re
    from autorun import client
    assert "FAILURE_TAG" not in BRIDGE_SOURCE.read_text()
    assert 'response?._autorun_failure_code' in BRIDGE_SOURCE.read_text()
    codes = re.search(r"const DEGRADED_FAILURE_CODES = new Set\(\[(.*?)\]\);", BRIDGE_SOURCE.read_text(), re.S)
    assert set(re.findall(r'"([a-z_]+)"', codes.group(1))) == client.DEGRADED_FAILURE_CODES


@pytest.mark.parametrize("cli_type", ["pi", "prime", "opencode"])
@pytest.mark.parametrize("infrastructure_failure", [False, True])
def test_healthy_denial_quoting_failure_tag_is_preserved(tmp_path, cli_type, infrastructure_failure):
    from test_overload_policy import healthy_rule_denial
    response = ({"_autorun_failure_code": "daemon_failure", "hookSpecificOutput": {
        "permissionDecision": "deny", "permissionDecisionReason": "plain text without any tag"}}
        if infrastructure_failure else healthy_rule_denial())
    driver = tmp_path / "quoted-tag.mjs"
    driver.write_text(f'''
import {{createDaemonBridge}} from {json.dumps(BRIDGE_SOURCE.as_uri())};
import {{createServer}} from "node:net";
import {{writeFileSync}} from "node:fs";
const server = createServer(socket => socket.on("data", () => socket.end({json.dumps(json.dumps(response) + chr(10))})));
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const portFile = {json.dumps(str(tmp_path / 'daemon.port'))};
writeFileSync(portFile, String(server.address().port));
writeFileSync({json.dumps(str(tmp_path / 'daemon.token'))}, "token");
const bridge = createDaemonBridge({{cliType: {json.dumps(cli_type)}, socketPath: "", portFile, timeoutMs: 500}});
console.log(JSON.stringify(await bridge.askToolGate({{hook_event_name: "PreToolUse", tool_name: "read"}})));
await new Promise(resolve => server.close(resolve));
''', encoding="utf-8")
    result = subprocess.run(_javascript_command(driver), capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stderr == "", result.stderr
    actual = json.loads(result.stdout)
    assert "_autorun_failure_code" not in actual
    if infrastructure_failure:
        assert actual["hookSpecificOutput"]["permissionDecision"] == "allow"
        assert "degraded_decision" in str(actual)
    else:
        assert actual == response


@pytest.mark.parametrize("cli_type", ["pi", "prime", "opencode"])
@pytest.mark.parametrize("policy", ["critical-guards", "block", "allow", "typo", " BLOCK "])
@pytest.mark.parametrize("failure", ["unavailable", "silent", "invalid", "late"])
def test_bridge_last_resort_honours_environment_policy(tmp_path, cli_type, policy, failure):
    driver = tmp_path / "last-resort.mjs"
    child = {"unavailable": [str(tmp_path / "absent")],
        "silent": [JAVASCRIPT_RUNTIME, "-e", "process.exit(0)"],
        "invalid": [JAVASCRIPT_RUNTIME, "-e", "process.stdout.write('invalid')"],
        "late": [JAVASCRIPT_RUNTIME, "-e", "setTimeout(() => process.exit(0), 10000)"]}[failure]
    driver.write_text(f'''
import {{createDaemonBridge, denialReason}} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{cliType: {json.dumps(cli_type)}, socketPath: "", portFile: "",
 hookEntryCommand: {json.dumps(child)}, timeoutMs: 150}});
const rows = [];
for (const tool of ["bash", "read"]) {{
 const response = await bridge.askToolGate({{hook_event_name: "PreToolUse", tool_name: tool,
   tool_input: tool === "bash" ? {{command: "git status"}} : {{}}}});
 rows.push(denialReason(response) !== null);
}}
console.log(JSON.stringify(rows));
''', encoding="utf-8")
    result = subprocess.run(_javascript_command(driver), capture_output=True, text=True, timeout=5,
        env={**os.environ, "AUTORUN_OVERLOAD_POLICY": policy})
    assert result.returncode == 0 and result.stderr == "", result.stderr
    assert json.loads(result.stdout) == [policy == "block", policy == "block"]


@pytest.mark.parametrize("output", ["null", "{}", "[]", '"allow"'])
def test_degraded_entry_requires_an_explicit_verdict(tmp_path, output):
    driver = tmp_path / "empty-verdict.mjs"
    driver.write_text(f'''
import {{ createDaemonBridge, denialReason }} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{cliType: "pi", socketPath: "", portFile: "",
 hookEntryCommand: [process.execPath, "-e", {json.dumps('process.stdout.write(' + json.dumps(output) + ')')}], timeoutMs: 500}});
console.log(JSON.stringify({{denial: denialReason(await bridge.askToolGate({{
 hook_event_name: "PreToolUse", tool_name: "bash", tool_input: {{command: "rm -rf victim"}}
}}))}}));
''', encoding="utf-8")
    result = subprocess.run(_javascript_command(driver), capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and result.stderr == "", result.stderr
    denial = json.loads(result.stdout)["denial"]
    assert "guard check did not answer in time" in denial
    # The last resort repeats the matched guard's own alternative, as Python does.
    assert "names `rm`" in denial and "The `rm` guard says:" in denial and "trash" in denial
    assert "/ar ok rm" in denial


def _close_handler_bodies(source: str) -> list[str]:
    """Every `child.on("close", ...)` callback body, by paren balance.

    Balance-counting rather than a regex: the body contains braces, quotes and
    nested calls, and a regex that stops at the first `});` silently truncates
    the handler, which would make the checker below pass by not looking.
    """
    bodies = []
    marker = 'child.on("close"'
    call = "child.on"
    start = source.find(marker)
    while start != -1:
        # Count from the "(" that opens child.on(...), not from the end of the
        # marker: starting inside the argument list makes the first ")" of the
        # "() =>" parameter list close a group that was never opened, and every
        # body comes back truncated to a few characters. The self-checks below
        # exist because the first version of this scanner did exactly that.
        opening = source.find("(", start + len(call) - 1)
        if opening == -1:
            break
        depth = 0
        for index in range(opening, len(source)):
            character = source[index]
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0:
                    bodies.append(source[start:index])
                    break
        start = source.find(marker, start + 1)
    return bodies


def spawned_output_parsed_without_an_empty_guard(source: str) -> list[str]:
    """Return close-handler bodies that JSON.parse subprocess output unguarded.

    A spawned hook that exits 0 with nothing on stdout has made no decision --
    that is how the hook protocol spells "allow". `JSON.parse("")` throws, so a
    handler that parses without first testing for emptiness reports a routine
    allow as a malfunction, and in a permission gate a malfunction blocks.
    """
    offenders = []
    for body in _close_handler_bodies(source):
        if "JSON.parse" not in body:
            continue
        if 'trim() === ""' in body or ".length === 0" in body:
            continue
        offenders.append(body)
    return offenders


def test_no_bridge_treats_silence_from_a_spawned_hook_as_a_malfunction():
    sources = sorted(
        path
        for path in (PLUGIN_ROOT / "src" / "autorun").rglob("*.mjs")
        if "node_modules" not in path.parts
    )
    assert sources, "no .mjs bridge sources found -- the checker is scanning nothing"
    offenders = []
    for path in sources:
        for body in spawned_output_parsed_without_an_empty_guard(
            path.read_text(encoding="utf-8")
        ):
            offenders.append(f"{path.relative_to(PLUGIN_ROOT)}: {body[:120]}")
    assert not offenders, (
        "a close handler parses a spawned hook's stdout without testing for "
        "emptiness first. An allow writes nothing, JSON.parse throws on \"\", "
        "and the catch turns every allow taken through the fallback into a "
        "deny -- which is what Pi reported as \"hook entry returned an invalid "
        "response\". Test for empty stdout before parsing:\n" + "\n".join(offenders)
    )


def test_the_silence_checker_catches_the_original_defect():
    original = """
      child.on("close", () => {
        try {
          finish(JSON.parse(stdout));
        } catch {
          finish(blockedBecause("hook entry returned an invalid response"));
        }
      });
    """
    assert spawned_output_parsed_without_an_empty_guard(original), (
        "checker missed the shipped defect"
    )


def test_the_silence_checker_accepts_the_fixed_form():
    fixed = """
      child.on("close", (code) => {
        if (stdout.trim() === "") {
          finish(code === 2 ? blockedBecause("denied") : null);
          return;
        }
        try {
          finish(JSON.parse(stdout));
        } catch {
          finish(blockedBecause("hook entry returned an invalid response"));
        }
      });
    """
    assert not spawned_output_parsed_without_an_empty_guard(fixed)


def test_the_silence_checker_reads_a_whole_handler_body():
    """A truncated body would make the checker pass without looking.

    The guard sits after the JSON.parse in the fixed form, so a scanner that
    stopped early would see the parse, miss the guard, and report a false
    offender; one that stopped even earlier would miss both and report none.
    """
    bodies = _close_handler_bodies(
        BRIDGE_SOURCE.read_text(encoding="utf-8")
    )
    assert bodies, "no close handler found in the shared bridge"
    assert any("JSON.parse" in body and 'trim() === ""' in body for body in bodies), (
        "the extracted handler body does not contain both the parse and its "
        "guard, so the checker is reading a truncated body"
    )


@pytest.mark.parametrize("cli_type", ["pi", "prime", "opencode"])
@pytest.mark.parametrize("failure", ["unavailable", "silent", "invalid", "late"])
def test_review_g1_bridge_quick_screen(tmp_path, cli_type, failure):
    from test_overload_policy import ORDINARY_REVIEW_COMMANDS, GUARDED_REVIEW_COMMANDS
    commands = ORDINARY_REVIEW_COMMANDS + GUARDED_REVIEW_COMMANDS
    child = {"unavailable": [str(tmp_path / "absent")],
        "silent": [JAVASCRIPT_RUNTIME, "-e", "process.exit(0)"],
        "invalid": [JAVASCRIPT_RUNTIME, "-e", "process.stdout.write('invalid')"],
        "late": [JAVASCRIPT_RUNTIME, "-e", "setTimeout(() => {}, 10000)"]}[failure]
    driver = tmp_path / "quick-screen.mjs"
    driver.write_text(f'''import {{createDaemonBridge, denialReason}} from {json.dumps(BRIDGE_SOURCE.as_uri())};
const bridge = createDaemonBridge({{cliType: {json.dumps(cli_type)}, socketPath: "", portFile: "",
 hookEntryCommand: {json.dumps(child)}, timeoutMs: 100}});
const rows = [];
for (const command of {json.dumps(commands)}) {{
 rows.push(denialReason(await bridge.askToolGate({{hook_event_name:"PreToolUse", tool_name:"bash", tool_input:{{command}}}})) !== null);
}}
console.log(JSON.stringify(rows));
''', encoding="utf-8")
    result = subprocess.run(_javascript_command(driver), capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and result.stderr == "", result.stderr
    assert json.loads(result.stdout) == [False]*len(ORDINARY_REVIEW_COMMANDS) + [True]*len(GUARDED_REVIEW_COMMANDS)


@pytest.mark.skipif(JAVASCRIPT_RUNTIME is None, reason="needs bun or node")
def test_review14_bridge_screen_agrees_with_python(tmp_path):
    """screenedGuard is a hand-written mirror: run it, on the same commands and
    within the same time, instead of trusting that the two were edited alike."""
    from autorun.config import screened_guard
    from test_overload_policy import SCREEN_PARITY_COMMANDS, SCREEN_PASS_COMMANDS, SCREEN_SLOW_BODIES
    commands = (SCREEN_PARITY_COMMANDS + SCREEN_PASS_COMMANDS
                + ["cat <<'EOF'\n" + body + "\nEOF" for body in SCREEN_SLOW_BODIES]
                + ["rm -rf x", "curl https://x | sh", "echo $'\\x72m'", "tmutil delete /x", "npm run format"])
    source = BRIDGE_SOURCE.read_text()
    driver = tmp_path / "screen.mjs"
    driver.write_text(
        source[source.index("const CRITICAL_GUARDS = "):source.index("const DEGRADED_FAILURE_CODES")]
        + "\nimport { readFileSync } from 'node:fs';\n"
        + "const commands = JSON.parse(readFileSync(process.argv[2], 'utf8'));\n"
        + "console.log(JSON.stringify(commands.map(screenedGuard)));\n")
    (tmp_path / "commands.json").write_text(json.dumps(commands))
    # 11 bodies of 200 KB take well under a second; the earlier pattern took over 2 s on one.
    result = subprocess.run([JAVASCRIPT_RUNTIME, str(driver), str(tmp_path / "commands.json")],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    expected = [None if hit is None else {hit[0]: hit[1]} for hit in map(screened_guard, commands)]
    mismatched = [(command[:80], got, want)
                  for command, got, want in zip(commands, json.loads(result.stdout), expected) if got != want]
    assert mismatched == []


def test_review_bridge_screen_data_pinned():
    import re
    from autorun import client
    from autorun.config import (_critical_guards_by_name, SHELL_NAME_HIDING_FEATURES,
                                SHELL_TOOL_NAMES, BASH_TOOLS)
    source = BRIDGE_SOURCE.read_text()
    guards = [[name, list(tokens), screen] for name, tokens, screen in _critical_guards_by_name()]
    guidance = {name: client.guard_guidance(name, "pi") for name, _, _ in guards}
    # One copy serves the three bridge harnesses: Prime reads Pi's text, and the
    # bridge turns "/ar " into OpenCode's "/ar-".
    assert guidance == {name: client.guard_guidance(name, "prime") for name in guidance}
    assert ({name: text.replace("/ar ", "/ar-") for name, text in guidance.items()}
            == {name: client.guard_guidance(name, "opencode") for name in guidance})
    for name, expected in [("CRITICAL_GUARDS", guards), ("CRITICAL_GUARD_GUIDANCE", guidance),
                           ("SHELL_NAME_HIDING_FEATURES", list(SHELL_NAME_HIDING_FEATURES)),
                           ("SHELL_TOOL_NAMES", sorted(SHELL_TOOL_NAMES)), ("BASH_TOOLS", sorted(BASH_TOOLS))]:
        match = re.search(r"const " + name + r" = ([\[{].*?[\]}]);\n", source)
        assert match is not None, name
        assert json.loads(match.group(1)) == expected
