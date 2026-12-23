"""Single source of truth for AI coding CLI platforms supported by autorun.

Adding a hook-capable CLI requires one named HookProtocol value and one
Platform(...) registration, plus an install function only when its packaging
differs. Detection, event maps, response behavior, tools, and installation
metadata are then discoverable from this module instead of parallel tables.

Thread-safety:
    Platform is a frozen+slots dataclass — fields cannot mutate after
    construction. PLATFORMS is read-only after module import (register
    raises on duplicate insertion).

Multi-process safety:
    All fields are immutable primitives, a frozen HookProtocol value, or plain
    dict (used for ordered mappings; treated as read-only).
    Child processes that import this module observe identical data.

Multi-session safety:
    No session-scoped data lives on Platform; session state belongs in
    EventContext / SessionStateManager.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from functools import lru_cache
from typing import Callable, Mapping

DEGRADED_EVENT_CODE = "degraded_decision"
SHELL_COMMAND_KEYS = ("command", "cmd", "CommandLine")


def is_shell_tool(tool_name: str, tool_input: object, cli_type: str) -> bool:
    """Check registered shells and exec-style name suffixes, never input keys."""
    from .config import BASH_TOOLS, SHELL_TOOL_NAMES

    return (tool_name in BASH_TOOLS
            or tool_name == platform_for(cli_type).tool_names.get("bash")
            or re.split(r"__|[./:]", tool_name or "")[-1].lower() in SHELL_TOOL_NAMES)


def normalize_tool_payload(payload: dict, cli_type: str) -> tuple[str, tuple[dict, ...]]:
    """Return identity and distinct populated input envelopes without merging.

    Conflicting envelopes must each be checked: deny if any command is guarded.
    """
    tool_call = payload.get("toolCall")
    tool_call = tool_call if isinstance(tool_call, dict) else {}
    envelopes = []
    for raw in (payload.get("tool_input"), payload.get("toolInput"), tool_call.get("args")):
        if not isinstance(raw, dict) or not raw or raw in envelopes:
            continue
        inputs = dict(raw)
        for native, canonical in platform_for(cli_type).tool_input_aliases.items():
            value = inputs.get(native)
            if canonical not in inputs and value is not None:
                inputs[canonical] = value
        envelopes.append(inputs)
    return (payload.get("tool_name") or payload.get("toolName") or tool_call.get("name", ""),
            tuple(envelopes) or ({},))


def shell_command_from_tool_input(tool_input: object) -> str:
    """First non-empty command; flatten argv lists/tuples and quote each str()."""
    if not isinstance(tool_input, dict):
        return ""
    for key in SHELL_COMMAND_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, (list, tuple)):
            import shlex

            words = []
            pending = list(reversed(value))
            while pending:
                word = pending.pop()
                if isinstance(word, (list, tuple)):
                    pending.extend(reversed(word))
                else:
                    words.append(str(word))
            if words:
                return shlex.join(words)
    return ""


def hook_payload_cwd(payload: dict) -> str | None:
    """Session directory for both healthy dispatch and stateless git probes."""
    paths = payload.get("workspacePaths")
    workspace = paths[0] if isinstance(paths, list) and paths and isinstance(paths[0], str) else None
    return payload.get("_cwd") or payload.get("cwd") or workspace


def process_home() -> Path:
    """The home every harness, the daemon and the installer resolve.

    ``Path.home()``: ``$HOME`` on POSIX and ``USERPROFILE`` on Windows, where
    Python has ignored ``HOME`` since 3.8; Node's ``os.homedir()``, which
    Claude Code, Gemini CLI and the Pi bridge use, follows the same rule. The
    installer preferred ``$HOME`` everywhere, so on Windows with a mapped
    ``HOME`` it installed where no harness reads. Tests redirect both
    variables (test_cross_platform_spec.py), so both platforms stay isolated.
    """
    return Path.home()


# How long a candidate bash may take to run `exit 0` before it is passed over.
_SHELL_PROBE_TIMEOUT_SECONDS = 10


_found_shell: list[str] = []


def posix_shell(timeout: float = _SHELL_PROBE_TIMEOUT_SECONDS) -> str | None:
    """A bash that runs, or None: the shell user-written POSIX commands need.

    ``shell=True`` is ``/bin/sh`` (dash on Debian and Ubuntu) on POSIX and
    ``cmd.exe`` on Windows, so ``test -f package.json`` fails there. On Windows
    Git for Windows' bash comes first, as Claude Code uses it for hooks: PATH's
    ``bash`` is usually the WSL launcher, which exits 1 with no distribution
    installed and otherwise runs in a different filesystem. A shell found is
    remembered for the process; none found is probed again next time.
    ``timeout`` bounds all candidates' probes together.
    """
    if _found_shell:
        return _found_shell[0]
    deadline = time.monotonic() + timeout
    candidates = []
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            candidates.append(str(Path(git).resolve().parents[1] / "bin" / "bash.exe"))
    candidates.append(shutil.which("bash"))
    for candidate in filter(None, candidates):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            probe = subprocess.run(
                [candidate, "-c", "exit 0"],
                capture_output=True,
                timeout=remaining,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            _found_shell.append(candidate)
            return candidate
    return None


# The register(Platform(...)) declarations below provide Click/Typer-like
# declarative configuration: callers look up typed behavior instead of
# branching on harness names.


@dataclass(frozen=True, slots=True)
class TaskToolSwitch:
    """The documented setting that makes a harness offer its native task tools.

    Harnesses have been turning their task tools into opt-ins: Claude Code
    offers them only to older models since 2.1.268 unless
    ``CLAUDE_CODE_ENABLE_TODO_TOOLS=1``; Qwen Code registers ``todo_write`` only
    with ``tools.todoWrite.enabled`` since 0.24.0. A gate that demands a tool
    the session was never given can deny every later call, so the switch is
    data here and two consumers read it:

    - the installer sets ``settings_path`` to ``value`` in the JSON file
      ``settings_file`` under the harness's config directory, only when the
      user has not set it, and removes only a value it recorded setting;
    - when ``env`` names a variable the harness passes to hook processes,
      ``hooks/hook_entry.py`` forwards it, and a truthy value is evidence the
      task tools exist. Any ``env_off`` variable set false withdraws that
      evidence: it swaps the tools for ones this registry does not list;
    - otherwise ``core.task_tools_proven_by_settings`` reads the setting from
      the harness's workspace and user settings files.
    """

    settings_file: str
    settings_path: tuple[str, ...]
    value: object
    source: str
    env: str = ""
    env_off: tuple[str, ...] = ()
    #: False when the setting makes the tool exist but not always callable,
    #: so it may be installed yet never counts as evidence (Codex Plan mode
    #: rejects update_plan with the setting on).
    proves_tools: bool = True

    def forwarded_env(self) -> tuple[str, ...]:
        """Every variable a hook process must forward for this switch."""
        return tuple(name for name in (self.env, *self.env_off) if name)


@dataclass(frozen=True, slots=True)
class HostTaskList:
    """A host application that runs this harness and may keep its own task list.

    Such a host tells the model to track work in ``tool`` instead of the
    harness's task tools. The variables below only say the host is there; they
    do not prove the tool is attached: a desktop Code-tab session with both
    variables had working TaskCreate/TaskUpdate and no ``mcp__ccd_turn__*``
    tool (2026-11-17). So they make the host a candidate only. autorun treats
    the list as the session's once it has seen the session call ``tool``
    (``EventContext.host_task_list_in_use``, recorded by
    ``task_lifecycle.record_host_task_list_use``); until then the session is
    judged as a terminal session and the SessionStart text is conditional on
    the tool existing. A nested ``claude`` that inherits the desktop variables
    is just that case: it never calls the tool, so it keeps Task tools and the
    gates.

    The host is recognised from variables the harness process carries, which
    both hook paths forward (:func:`forwarded_harness_env_names`):
    ``entrypoint_env`` equal to ``entrypoint``, and ``tools_env`` naming at
    least one tool that starts with ``tool_prefix`` (the MCP server that owns
    ``tool`` is attached). ``source`` records where those values were observed.
    """

    entrypoint_env: str
    entrypoint: str
    tools_env: str
    tool_prefix: str
    tool: str
    source: str

    def forwarded_env(self) -> tuple[str, ...]:
        """Every variable a hook process must forward to recognise this host."""
        return (self.entrypoint_env, self.tools_env)

    def matches(self, harness_env: "Mapping[str, str]") -> bool:
        if str(harness_env.get(self.entrypoint_env, "")).strip() != self.entrypoint:
            return False
        tools = re.split(r"[\s,]+", str(harness_env.get(self.tools_env, "")))
        return any(name.startswith(self.tool_prefix) for name in tools)


@dataclass(frozen=True, slots=True)
class SkillRoute:
    """Where one harness loads skills from when autorun does not use the
    shared ``~/.agents/skills`` root.

    One concept, one representation. This replaces three: a ``skills_subdir``
    path fragment, an ``extensions_subdir`` path fragment, and the absence of
    both — which made Codex (skills ship inside its plugin package) and
    ForgeCode (no native route at all) indistinguishable. The reporting code
    could not tell them apart either, so it described ForgeCode as having a
    plugin package that no installer writes.

    ``destinations`` takes the harness's already-resolved config directory
    because resolving it lives in ``install`` and this module must not import
    it. ``describe`` exists so no caller has to reconstruct a route's name
    from the shape of its return value.

    Subclasses override only where a harness genuinely differs, the same
    contract :class:`HookProtocol` uses for wire formats.
    """

    def destinations(
        self, config_dir: Path | None, *, home: Path | None = None
    ) -> tuple[Path, ...]:
        """Return every directory this route writes. Empty means none."""
        return ()

    def describe(self) -> str:
        """Return a phrase naming this route for dry runs and status output."""
        return "no native skill route"


@dataclass(frozen=True, slots=True)
class ConfigDirSkills(SkillRoute):
    """A skills directory inside the harness's own config directory."""

    subdir: str = "skills"

    def destinations(
        self, config_dir: Path | None, *, home: Path | None = None
    ) -> tuple[Path, ...]:
        return () if config_dir is None else (config_dir / self.subdir,)

    def describe(self) -> str:
        return f"config-dir {self.subdir}/"


@dataclass(frozen=True, slots=True)
class ExtensionSkills(SkillRoute):
    """Skills bundled inside an installed extension or plugin directory.

    Gemini and Qwen call the directory ``extensions``; Antigravity calls it
    ``plugins``. All three discover ``<unit>/skills/`` automatically, so the
    only difference is the name of the containing directory.
    """

    subdir: str = "extensions"

    def destinations(
        self, config_dir: Path | None, *, home: Path | None = None
    ) -> tuple[Path, ...]:
        return () if config_dir is None else (config_dir / self.subdir,)

    def describe(self) -> str:
        return f"installed {self.subdir}/"


@dataclass(frozen=True, slots=True)
class HomeDirSkills(SkillRoute):
    """A skills directory addressed from the home directory, not config_dir.

    Needed because a harness may read a root that is not under its own
    config directory: OpenCode reads Claude's ``~/.claude/skills`` as one of
    its own tiers. Antigravity's global root,
    ``~/.gemini/config/skills``, likewise sits beside its config dir rather
    than inside it.
    """

    subdir: str = ""

    def destinations(
        self, config_dir: Path | None, *, home: Path | None = None
    ) -> tuple[Path, ...]:
        """Resolve against the process home.

        ``Path.home()`` honours ``$HOME``, which is this repository's isolation
        seam: install tests redirect it with ``monkeypatch.setenv("HOME", ...)``
        and the sandboxed-install recipe does the same. Threading a separate
        home argument through every route would add a second mechanism for one
        question, and an optional one at that — a caller omitting it would
        silently get the real home instead of a type error.
        """
        root = home if home is not None else process_home()
        return (root / self.subdir,) if self.subdir else ()

    def describe(self) -> str:
        return f"~/{self.subdir}"


@dataclass(frozen=True, slots=True)
class PluginPackageSkills(SkillRoute):
    """Skills carried inside an installed or staged plugin package.

    Claude's installed marketplace package needs no resolver. Codex's staged
    package lives at a configurable path (``codex_plugin_source_dir``, default
    ``~/plugins``), so its ``resolver`` holds the function itself rather than
    its name and construction proves the target is callable.
    """

    resolver: Callable[[Path | None], Path] | None = None

    def destinations(
        self, config_dir: Path | None, *, home: Path | None = None
    ) -> tuple[Path, ...]:
        return () if self.resolver is None else (self.resolver(home),)

    def describe(self) -> str:
        return "installed plugin package"


@dataclass(frozen=True, slots=True)
class ConfigPackageSkills(SkillRoute):
    """Skills carried by one package per plugin inside a harness config dir."""

    packages_subdir: str = "packages"
    skills_subdir: str = "skills"

    def plugin_destinations(
        self, config_dir: Path | None, plugin: str
    ) -> tuple[Path, ...]:
        return () if config_dir is None else (
            config_dir / self.packages_subdir / plugin / self.skills_subdir,
        )

    def describe(self) -> str:
        return f"config-dir {self.packages_subdir}/<plugin> package"


def is_packaged_skill_route(route: object) -> bool:
    """Whether skills are staged as part of a larger extension/package tree."""
    return isinstance(route, (ExtensionSkills, PluginPackageSkills, ConfigPackageSkills))


@dataclass(frozen=True, slots=True)
class CombinedSkillRoutes(SkillRoute):
    """A harness that loads skills from more than one native location.

    No registered harness needs this today, but the capability predates the
    route objects: reading two roots off an ``or`` of two optional fields
    silently dropped the second one, and the guard against that regression is
    older than this class. Composing routes keeps every destination reported
    and gives a new harness variation somewhere to go that is not a new field.
    """

    routes: tuple[SkillRoute, ...] = ()

    def destinations(
        self, config_dir: Path | None, *, home: Path | None = None
    ) -> tuple[Path, ...]:
        def resolve(route: SkillRoute) -> tuple[Path, ...]:
            try:
                return route.destinations(config_dir, home=home)
            except TypeError as error:
                if "unexpected keyword argument 'home'" not in str(error):
                    raise
                # Keep compatibility with third-party route objects written
                # against the pre-Context.home protocol.
                return route.destinations(config_dir)

        return tuple(
            destination
            for route in self.routes
            for destination in resolve(route)
        )

    def describe(self) -> str:
        return " AND ".join(route.describe() for route in self.routes) or (
            SkillRoute.describe(self)
        )


@dataclass(frozen=True, slots=True)
class NoNativeSkillRoute(SkillRoute):
    """The harness has no directory or package autorun can write skills to.

    ForgeCode and OpenCode both read the shared ``~/.agents/skills`` root and
    ship no extension or plugin package. Saying so plainly is the point: the
    previous fallback claimed a plugin package for them, which reads as
    coverage rather than as the gap it is.
    """

    def describe(self) -> str:
        return (
            "no native skill route: this harness has no skills directory and "
            "no plugin package, so nothing is written"
        )


def _codex_plugin_package_dir(home: Path | None = None) -> Path:
    """Return the skill root inside Codex's staged plugin directory."""
    from .installer.discovery import codex_plugin_source

    return codex_plugin_source(home=home) / "skills"


@dataclass(frozen=True, slots=True)
class HookProtocol:
    """One harness CLI's hook wire contract.

    Workflow:
    - ``EventContext.respond`` asks this contract to serialize tool decisions,
      blocked context events, and Stop rejection.
    - ``client`` asks it for fail-closed daemon errors and unhandled-hook output.
    - ``validate_hook_response`` asks it for any harness-only schema filtering.
    - ``install`` asks it to translate the shared hook manifest.

    Permission decisions reject or allow one TOOL while the AI keeps running.
    A Stop-blocking decision rejects the Stop event and makes the AI continue
    its task. Neither operation should set session ``continue`` false, because
    that ends the agent loop instead of safely redirecting it.

    The fields below declare wire-level differences; named subclasses contain
    the few behavioral exceptions. ``capability_snapshot`` exposes both.
    """

    name: str
    # Where a PreToolUse permission decision appears in native JSON.
    pretool_decision_location: str = "root_and_hook_specific_output"
    # Native decision vocabulary and whether a harness can ask the user.
    supports_ask_decision: bool = False
    root_allow_decision: str = "approve"
    root_block_decision: str = "block"
    # The native decision value that rejects a Stop event so work continues.
    stop_blocking_decision: str = "block"
    # True when Stop accepts exactly decision/reason, with no common fields.
    stop_response_uses_only_decision_and_reason: bool = False
    # True when an installed hook must emit JSON even when no handler responds.
    requires_json_for_unhandled_hook: bool = False
    # UserPromptSubmit/PostToolUse events that accept a top-level block decision.
    # UserPromptSubmit rejection prevents prompt submission; PostToolUse cannot
    # undo an already-run tool and instead attaches the reason to its result.
    # In both cases the AI loop stays active. Empty means feedback-only fallback.
    context_events_with_block_decision: frozenset[str] = field(default_factory=frozenset)
    # Native manifest layout: container key plus events that omit matcher groups.
    hook_manifest_container_key: str = "hooks"
    manifest_events_with_flat_handlers: frozenset[str] = field(default_factory=frozenset)
    manifest_events_without_matchers: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        locations = {"root_and_hook_specific_output", "hook_specific_output", "root"}
        if self.pretool_decision_location not in locations:
            raise ValueError(f"Unknown PreToolUse decision location: {self.pretool_decision_location}")

    def normalize_tool_decision(self, decision: str) -> str:
        if decision not in {"allow", "deny", "ask", "block"}:
            return "deny"
        if decision == "block":
            return "deny"
        return decision if decision != "ask" or self.supports_ask_decision else "deny"

    def block_decision_for_context_event(self, autorun_event: str, reason: str) -> dict | None:
        """Return native block feedback, or None for feedback-only fallback.

        A UserPromptSubmit block rejects that prompt. A PostToolUse block only
        annotates the completed result; it never rolls back the tool. Neither
        response ends the AI loop because ``continue`` remains true.
        """
        if autorun_event not in self.context_events_with_block_decision:
            return None
        return {
            "decision": self.root_block_decision,
            "reason": reason,
            "continue": True,
            "stopReason": "",
            "suppressOutput": False,
            "systemMessage": reason,
        }

    def context_response(
        self,
        *,
        event_name: str,
        system_message: str,
        root_reason: str,
        additional_context: str | None,
    ) -> dict:
        """Serialize an allowed UserPromptSubmit/PostToolUse response."""
        response = {
            "continue": True,
            "stopReason": "",
            "suppressOutput": False,
            "systemMessage": system_message,
            "decision": self.root_allow_decision,
            "reason": root_reason,
        }
        if additional_context is not None:
            response["hookSpecificOutput"] = {
                "hookEventName": event_name,
                "additionalContext": additional_context,
            }
        return response

    def pretool_response(self, decision: str, reason: str, event_name: str) -> dict:
        """Serialize a tool decision while keeping the agent loop alive.

        CRITICAL SEMANTICS:
        1. Permission decisions control the TOOL, not the AI. ``continue=True``
           therefore accompanies dual-schema responses; ``continue=False``
           would stop the agent session rather than safely deny one tool.
        2. ``root_and_hook_specific_output`` retains both the legacy root
           decision and hookSpecificOutput for Claude/Gemini compatibility.
           Qwen uses ``hook_specific_output`` only; Agy uses ``root`` only.
        3. ``hookSpecificOutput.permissionDecisionReason`` is the canonical
           portable message for nested-output protocols and is always populated.
           Portable tests should assert it instead of a duplicate root reason.
        4. Claude deny may deliberately hide JSON ``reason`` and
           ``systemMessage`` because its exit-2 workaround sends the same text
           on stderr; duplicating all channels produces triple printing. The
           canonical hookSpecificOutput reason remains present.

        Exit code 0 means the hook completed, even when JSON denies a tool.
        Claude's separately configured exit-2 workaround reports the denial as
        a blocking hook error; other harnesses use exit 0 plus native JSON.
        """
        decision = self.normalize_tool_decision(decision)
        hook_output = {
            "hookEventName": event_name,
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
        if self.pretool_decision_location == "hook_specific_output":
            return {"hookSpecificOutput": hook_output}
        if self.pretool_decision_location == "root":
            return {
                "decision": self.root_allow_decision if decision == "allow" else decision,
                "reason": reason,
            }
        return {
            "decision": (self.root_allow_decision if decision == "allow" else self.root_block_decision),
            "permissionDecision": decision,
            "reason": reason,
            "continue": True,
            "stopReason": "",
            "suppressOutput": False,
            "systemMessage": reason,
            "hookSpecificOutput": hook_output,
        }

    def pretool_notice(self, reason: str, event_name: str) -> dict:
        """Let a tool call go on, with a message, without approving it.

        The same as an allow where the harness still asks the user after one
        (Qwen Code 0.21.15 and Gemini CLI 0.51.0 act only on deny and ask).
        """
        return self.pretool_response("allow", reason, event_name)

    def response_to_reject_stop_and_continue(self, reason: str) -> dict:
        """Prevent a Stop while continuing work.

        ``decision`` blocks the Stop event and ``reason`` becomes continuation
        guidance. Never encode this action as ``continue=False``: that stops the
        entire agent. Claude/Gemini retain legacy common fields but omit
        ``systemMessage`` here: Claude Code renders ``systemMessage`` as its
        own standalone "<hook> says: <text>" history entry AND separately
        renders the block ``reason`` as a "<hook> hook error: <text>" row
        inside its "Ran N hooks" summary (confirmed by inspecting the
        installed Claude Code binary) — setting both duplicates the identical
        text on two UI surfaces. ``reason`` alone already drives blocking and
        continuation guidance; ``systemMessage`` here is pure redundant UI
        decoration. Current Codex, Qwen, and Agy use their minimal native
        decision/reason contracts and were never affected (their Stop
        renderers only ever populate one field from this response shape).
        """
        response = {"decision": self.stop_blocking_decision, "reason": reason}
        if self.stop_response_uses_only_decision_and_reason:
            return response
        return {
            "continue": True,
            **response,
            "stopReason": "",
            "suppressOutput": False,
        }

    def fail_closed_pretool_response(self, reason: str, event_name: str) -> dict:
        """Deny one tool when autorun cannot reach its permission daemon."""
        return self.pretool_response("deny", reason, event_name)

    def degraded_tool_response(self, decision: str, reason: str, event_name: str) -> dict:
        """Native tool verdict and notice, without importing daemon validation."""
        if event_name == "PermissionRequest":
            # PermissionRequest allow has no decision.message; systemMessage is
            # the common notice channel accepted by all three native protocols.
            if decision == "deny":
                return self.fail_closed_permission_request_response(reason, event_name)
            return {"systemMessage": reason, "hookSpecificOutput": {
                "hookEventName": event_name, "decision": {"behavior": "allow"},
            }}
        if self.name == "codex":
            if decision == "deny":
                return {"decision": "block", "hookSpecificOutput": {
                    "hookEventName": event_name, "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }}
            return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": reason}}
        response = (
            self.pretool_notice(reason, event_name)
            if decision == "allow"
            else self.pretool_response(decision, reason, event_name)
        )
        filtered = self.filter_response_to_harness_schema("PreToolUse", response)
        if filtered is not None:
            return filtered
        if self.name == "gemini":
            response.pop("permissionDecision", None)
        return response

    def fail_closed_permission_request_response(self, reason: str, event_name: str) -> dict:
        """Deny one PermissionRequest when autorun cannot reach its daemon.

        Claude Code, Codex and Qwen Code read this event's verdict only from
        ``hookSpecificOutput.decision`` and ignore ``permissionDecision``;
        Codex also rejects any field it does not declare for the event.
        https://code.claude.com/docs/en/hooks#permissionrequest-decision-control
        https://learn.chatgpt.com/docs/hooks
        https://qwenlm.github.io/qwen-code-docs/en/users/features/hooks/
        """
        return {
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "decision": {"behavior": "deny", "message": reason},
            }
        }

    def response_for_unhandled_hook(self, event: str | None = None) -> dict:
        """Return the native no-op output required when no handler responds."""
        return {"continue": True} if self.requires_json_for_unhandled_hook else {}

    def filter_response_to_harness_schema(self, event: str, response: dict) -> dict | None:
        """Return None so the shared response validator handles this harness."""
        return None

    @staticmethod
    def _with_installed_event(value: object, event: str) -> object:
        """Copy a manifest value and bind hook commands to their installed event."""
        if isinstance(value, list):
            return [HookProtocol._with_installed_event(item, event) for item in value]
        if not isinstance(value, dict):
            return value
        copied = {
            key: HookProtocol._with_installed_event(item, event)
            for key, item in value.items()
        }
        command = copied.get("command")
        if isinstance(command, str) and (
            "hook_entry.py" in command or "autorun --cli" in command
        ):
            if re.search(r"(?:^|\s)--event(?:=|\s+)\S+", command):
                copied["command"] = re.sub(
                    r"(?:(?<=\s)|^)--event(?:=|\s+)\S+",
                    f"--event {event}",
                    command,
                    count=1,
                )
            else:
                copied["command"] = f"{command} --event {event}"
        return copied

    def _manifest_handlers(self, groups: object, event: str) -> list[dict]:
        """Normalize one event's shared matcher groups to the harness shape."""
        valid_groups = [group for group in groups if isinstance(group, dict)] if isinstance(groups, list) else []
        if event in self.manifest_events_with_flat_handlers:
            handlers = [
                {key: value for key, value in handler.items() if key != "matcher"}
                for group in valid_groups
                for handler in (group.get("hooks", []) if isinstance(group.get("hooks"), list) else [group])
            ]
        elif self.hook_manifest_container_key == "hooks":
            handlers = [
                ({key: value for key, value in group.items() if key != "matcher"} if event in self.manifest_events_without_matchers else dict(group))
                for group in valid_groups
            ]
        else:
            handlers = [{"matcher": "*", **group} for group in valid_groups]
        return [self._with_installed_event(handler, event) for handler in handlers]

    def translate_manifest(self, data: dict, event_map: Mapping[str, str | None]) -> dict:
        """Translate the shared hook manifest to this harness CLI's contract."""
        source = data.get("hooks")
        if not isinstance(source, dict):
            return data
        translated: dict[str, list[dict]] = {}
        for event, groups in source.items():
            target = event_map.get(event)
            if target:
                translated.setdefault(target, []).extend(self._manifest_handlers(groups, target))
        if self.hook_manifest_container_key == "hooks":
            return {**data, "hooks": translated}
        return {self.hook_manifest_container_key: translated}


@dataclass(frozen=True, slots=True)
class ClaudeHookProtocol(HookProtocol):
    """Claude contract for the client exit-2 duplicate-message workaround.

    ``EventContext.respond`` still places the denial reason in
    ``hookSpecificOutput`` for the AI, but omits duplicate root JSON text when
    the client will print stderr.
    """

    def pretool_response(self, decision: str, reason: str, event_name: str) -> dict:
        # Explicit base call avoids zero-argument super()'s replacement-class
        # edge case in frozen dataclasses with slots=True.
        response = HookProtocol.pretool_response(self, decision, reason, event_name)
        if response.get("permissionDecision") == "deny":
            response["reason"] = ""
            response["systemMessage"] = ""
        elif reason and response.get("permissionDecision") == "allow":
            # On an allow, Claude Code shows systemMessage to the user only and
            # writes permissionDecisionReason to its debug log only.
            # https://code.claude.com/docs/en/hooks#pretooluse-decision-control
            response["hookSpecificOutput"]["additionalContext"] = reason
        return response

    def pretool_notice(self, reason: str, event_name: str) -> dict:
        """An allow without the decision: "allow" skips Claude Code's own
        permission prompt, and a warning is not an approval.
        https://code.claude.com/docs/en/hooks#pretooluse-decision-control
        """
        response = self.pretool_response("allow", reason, event_name)
        for name in ("decision", "permissionDecision", "reason"):
            response.pop(name, None)
        for name in ("permissionDecision", "permissionDecisionReason"):
            response["hookSpecificOutput"].pop(name, None)
        return response


@dataclass(frozen=True, slots=True)
class GeminiHookProtocol(HookProtocol):
    """Legacy Gemini CLI daemon-failure response contract.

    The common dual response is useful before validation, but a fail-closed
    client fallback must omit Claude's unsupported root permissionDecision.
    """

    def fail_closed_pretool_response(self, reason: str, event_name: str) -> dict:
        response = self.pretool_response("deny", reason, event_name)
        response.pop("permissionDecision", None)
        return response


@dataclass(frozen=True, slots=True)
class QwenHookProtocol(HookProtocol):
    """Qwen response filter used by ``validate_hook_response``.

    Qwen consumes hookSpecificOutput-only PreToolUse decisions. Blocking Stop
    responses stay compact to avoid rendering the same guidance twice, while
    allowed Stops retain Qwen's common ``systemMessage`` notice channel and
    optional ``additionalContext``.
    """

    @staticmethod
    def _invalid_pretool_response_reason(problem: str) -> str:
        """Return actionable fail-closed guidance for a malformed Qwen response."""
        return (
            f"[AR_EVENT_V1:invalid_qwen_pretool_response] {problem} "
            "The tool was blocked because autorun could not verify the permission "
            "decision. Check the autorun hook/daemon logs, run "
            "`autorun --restart-daemon`, then retry."
        )

    def response_for_unhandled_hook(self, event: str | None = None) -> dict:
        """Stop keeps only decision/reason (filter below), so its no-op is {}:
        the {"continue": true} the base class gives is what the filter strips."""
        if event in {"Stop", "SubagentStop"}:
            return {}
        return HookProtocol.response_for_unhandled_hook(self, event)

    def filter_response_to_harness_schema(self, event: str, response: dict) -> dict | None:
        """Keep only fields accepted by Qwen's documented native schema."""
        if event == "PreToolUse":
            hook_output = response.get("hookSpecificOutput")
            if "hookSpecificOutput" in response and not isinstance(hook_output, dict):
                reason = self._invalid_pretool_response_reason("Qwen PreToolUse hookSpecificOutput must be a JSON object.")
                return self.pretool_response("deny", reason, "PreToolUse")
            nested_decision = hook_output.get("permissionDecision") if hook_output is not None else None
            decision = nested_decision or response.get("permissionDecision") or response.get("decision")
            reason = (
                (hook_output.get("permissionDecisionReason") if hook_output is not None else None)
                or response.get("reason")
                or response.get("systemMessage")
                or ""
            )
            if decision not in {"allow", "deny", "ask", "block"}:
                reason = self._invalid_pretool_response_reason(
                    "Qwen PreToolUse response contained no permission decision"
                    if decision is None
                    else f"Qwen PreToolUse response contained unknown permission decision {decision!r}"
                )
                decision = "deny"
            native = self.pretool_response(decision, reason, "PreToolUse")
            # Qwen hands an allow's text to the model only as additionalContext
            # and to the user only as systemMessage.
            if decision == "allow" and reason:
                native["hookSpecificOutput"]["additionalContext"] = reason
                native["systemMessage"] = reason
            return native
        if event in {"Stop", "SubagentStop"}:
            compact = {key: response[key] for key in ("decision", "reason") if key in response}
            if response.get("decision") in {"block", "deny"}:
                return compact
            supported = {
                key: response[key]
                for key in (
                    "continue",
                    "stopReason",
                    "suppressOutput",
                    "systemMessage",
                    "hookSpecificOutput",
                )
                if key in response
            }
            return {**compact, **supported}
        return None


@dataclass(frozen=True, slots=True)
class AntigravityHookProtocol(HookProtocol):
    """Google Antigravity 2.0's event-specific hook wire contract."""

    @staticmethod
    def _message(response: dict) -> str:
        hook_output = response.get("hookSpecificOutput")
        nested = hook_output if isinstance(hook_output, dict) else {}
        for value in (
            response.get("reason"),
            response.get("systemMessage"),
            nested.get("additionalContext"),
            nested.get("permissionDecisionReason"),
        ):
            if isinstance(value, str) and value:
                return value
        return ""

    @staticmethod
    def _native_handler(handler: dict, event: str) -> dict:
        native = {key: value for key, value in handler.items() if key != "name"}
        command = native.get("command")
        if (
            isinstance(command, str)
            and ("hook_entry.py" in command or "autorun --cli" in command)
            and "--event" not in command
        ):
            native["command"] = f"{command} --event {event}"
        # The shared Gemini manifest stores milliseconds; Antigravity's field
        # is seconds. Round up so a sub-second budget never becomes 0.
        timeout = native.get("timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            native["timeout"] = max(1, -(-int(timeout) // 1000))
        return native

    def translate_manifest(
        self,
        data: dict,
        event_map: Mapping[str, str | None],
    ) -> dict:
        translated = HookProtocol.translate_manifest(self, data, event_map)
        events = translated.get(self.hook_manifest_container_key)
        if not isinstance(events, dict):
            return translated
        for event, entries in events.items():
            if not isinstance(entries, list):
                continue
            native_entries = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                handlers = entry.get("hooks")
                if isinstance(handlers, list):
                    native = [
                        self._native_handler(handler, event)
                        for handler in handlers
                        if isinstance(handler, dict)
                    ]
                    # hooks.md: only the tool events take a matcher group. A
                    # grouped SessionStart makes Antigravity reject the file.
                    if event in {"PreToolUse", "PostToolUse"}:
                        native_entries.append(
                            {"matcher": entry.get("matcher", "*"), "hooks": native}
                        )
                    else:
                        native_entries.extend(native)
                else:
                    native_entries.append(self._native_handler(entry, event))
            events[event] = native_entries
        return translated

    def response_for_unhandled_hook(self, event: str | None = None) -> dict:
        if event == "PreToolUse":
            return {"decision": "allow"}
        if event in {"Stop", "SubagentStop"}:
            return {"decision": ""}
        return {}

    def filter_response_to_harness_schema(
        self,
        event: str,
        response: dict,
    ) -> dict | None:
        """Emit only fields documented for the current native event."""
        if event == "PreToolUse":
            hook_output = response.get("hookSpecificOutput")
            nested = hook_output if isinstance(hook_output, dict) else {}
            decision = (
                response.get("decision")
                or response.get("permissionDecision")
                or nested.get("permissionDecision")
            )
            decision = {
                "approve": "allow",
                "block": "deny",
            }.get(decision, decision)
            reason = self._message(response)
            if decision not in {
                "allow",
                "deny",
                "ask",
                "force_ask",
                "deny_unless_prior_grant",
            }:
                decision = "deny"
                reason = (
                    "[AR_EVENT_V1:invalid_antigravity_pretool_response] "
                    "Antigravity PreToolUse received no valid permission decision; "
                    "the tool was blocked. Restart the autorun daemon, then retry."
                )
            native = {"decision": decision}
            if reason:
                native["reason"] = reason
            overrides = response.get("permissionOverrides")
            if isinstance(overrides, list):
                native["permissionOverrides"] = overrides
            return native
        if event == "PostToolUse":
            # `overwriteResult` replaces the tool's output, and not every
            # release sends the hook that output, so it cannot be appended to.
            # EventContext.respond queues the text for the next PreInvocation.
            return {}
        if event == "UserPromptSubmit" and "injectSteps" not in response:
            nested = response.get("hookSpecificOutput")
            for_user = response.get("systemMessage") or ""
            for_model = (nested.get("additionalContext") if isinstance(nested, dict) else "") or ""
            if response.get("decision") in {"block", "deny"}:
                return {
                    "injectSteps": [{"errorMessage": {"userMessage": self._message(response)}}],
                    "terminationBehavior": "terminate",
                }
            if for_user and for_user != for_model:
                # Shown to the user; the model reads only the inner systemMessage.
                step = {"systemMessage": for_model, "metadata": {"user_markdown": for_user}}
                return {"injectSteps": [{"systemMessage": step}]}
        if event in {"SessionStart", "BeforeModel", "UserPromptSubmit", "AfterModel"}:
            # Already native when the client filters what the daemon filtered.
            steps = response.get("injectSteps")
            message = self._message(response)
            if isinstance(steps, list) and steps:
                native = {"injectSteps": steps}
            elif message:
                native = {"injectSteps": [{"ephemeralMessage": message}]}
            else:
                native = {}
            if event == "AfterModel" and response.get("terminationBehavior") in {
                "force_continue",
                "terminate",
                "",
            }:
                native["terminationBehavior"] = response["terminationBehavior"]
            elif event in {"BeforeModel", "UserPromptSubmit"} and response.get("terminationBehavior") == "terminate":
                native["terminationBehavior"] = "terminate"
            return native
        if event in {"Stop", "SubagentStop"}:
            native = {
                "decision": "continue"
                if response.get("decision") == "continue"
                else ""
            }
            reason = self._message(response)
            if reason:
                native["reason"] = reason
            return native
        return {}


@dataclass(frozen=True, slots=True)
class CodexHookProtocol(HookProtocol):
    """Codex-only strict responses used by EventContext and the client.

    A blocked context event or daemon failure rejects only that hook/tool and
    leaves the agent loop running; unsupported Claude common fields are omitted.
    """

    def context_response(
        self,
        *,
        event_name: str,
        system_message: str,
        root_reason: str,
        additional_context: str | None,
    ) -> dict:
        if not system_message and additional_context in (None, ""):
            return {}
        response = {
            "continue": True,
            "stopReason": "",
            "suppressOutput": False,
            "systemMessage": system_message,
        }
        if additional_context is not None:
            response["hookSpecificOutput"] = {
                "hookEventName": event_name,
                "additionalContext": additional_context,
            }
        return response

    def fail_closed_pretool_response(self, reason: str, event_name: str) -> dict:
        return {
            "decision": "block",
            "reason": reason,
            "systemMessage": reason,
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            },
        }


# Protocol references and behavior are documented beside each Platform below.
# Claude: nested hookSpecificOutput permission decisions; block+reason rejects
# Stop; deny reasons may
# use the configured exit-2 workaround.
# https://code.claude.com/docs/en/hooks#stop-and-subagentstop-decision-control
CLAUDE_HOOKS = ClaudeHookProtocol(
    "claude",
    supports_ask_decision=True,
    # UserPromptSubmit: a denial rejects the prompt. Claude Code shows the
    # reason to the user, keeps the prompt text in the message, and adds
    # nothing to the context. The one handler that denies a prompt is the
    # cache guard's expiry check; command replies go through command_response,
    # which carries no decision, and a daemon failure on this event fails open.
    # https://code.claude.com/docs/en/hooks#userpromptsubmit-decision-control
    # PostToolUse stays feedback-only: Claude accepts block/reason there, but
    # existing deny() calls on that event were written as feedback.
    # https://code.claude.com/docs/en/hooks#posttooluse-decision-control
    # PreCompact: a block stops the compaction; for `/compact` Claude Code
    # shows the reason. The cache guard blocks only a manual one, since a
    # blocked automatic compaction leaves the context over its limit.
    # https://code.claude.com/docs/en/hooks#precompact
    context_events_with_block_decision=frozenset({"UserPromptSubmit", "PreCompact"}),
)

# Legacy Gemini CLI: root allow/deny decisions; deny rejects AfterAgent
# (autorun Stop). Retained for existing Gemini hook installations.
# https://github.com/google-gemini/gemini-cli/blob/main/docs/hooks/index.md
GEMINI_HOOKS = GeminiHookProtocol(
    "gemini",
    root_allow_decision="allow",
    root_block_decision="deny",
    stop_blocking_decision="deny",
    requires_json_for_unhandled_hook=True,
    # BeforeAgent: a deny ends the turn before any model request, leaves the
    # prompt out of the history and shows "Agent execution blocked: " plus
    # systemMessage (Gemini CLI 0.51.0 bundle, fireBeforeAgentHookSafe and
    # handleAgentExecutionBlockedEvent). AfterTool stays feedback-only.
    context_events_with_block_decision=frozenset({"UserPromptSubmit"}),
    # https://github.com/google-gemini/gemini-cli/blob/main/docs/hooks/writing-hooks.md
    # https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/hooks/types.ts
    # https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/hooks/hookAggregator.ts
)

# Qwen Code: Claude-like event names, hookSpecificOutput-only tool decisions,
# and compact decision/reason Stop responses.
# https://qwenlm.github.io/qwen-code-docs/en/users/features/hooks/
QWEN_HOOKS = QwenHookProtocol(
    "qwen",
    pretool_decision_location="hook_specific_output",
    supports_ask_decision=True,
    root_allow_decision="allow",
    root_block_decision="deny",
    stop_response_uses_only_decision_and_reason=True,
    requires_json_for_unhandled_hook=True,
    # UserPromptSubmit: a deny ends the turn before any model request and the
    # terminal shows the reason with the original prompt (Qwen Code 0.21.15
    # chunk-L7RG5PVT.js:149421-149452, "user_prompt_submit_blocked").
    context_events_with_block_decision=frozenset({"UserPromptSubmit"}),
    # DOCS/IMPLEMENTATION MISMATCH: Qwen's docs and PostToolUseOutput type expose
    # top-level decision/reason, and HookAggregator records a block. However,
    # firePostToolUseHook() never calls isBlockingDecision(); it stops only when
    # continue=false. Pre-protocol autorun emitted feedback-only responses here,
    # so retaining that contract avoids a misleading pseudo-block.
    # https://qwenlm.github.io/qwen-code-docs/en/users/features/hooks/#individual-hook-event-details
    # https://github.com/QwenLM/qwen-code/blob/main/packages/core/src/hooks/types.ts
    # https://github.com/QwenLM/qwen-code/blob/main/packages/core/src/hooks/hookAggregator.ts
    # https://github.com/QwenLM/qwen-code/blob/main/packages/core/src/core/toolHookTriggers.ts
    manifest_events_without_matchers=frozenset({"UserPromptSubmit", "Stop"}),
)

# Google Antigravity 2.0: every event has its own native response schema, and
# invocation/Stop handlers are flat under one named hook container.
# https://www.antigravity.google/docs/hooks
ANTIGRAVITY_HOOKS = AntigravityHookProtocol(
    "antigravity",
    pretool_decision_location="root",
    supports_ask_decision=True,
    root_allow_decision="allow",
    root_block_decision="deny",
    stop_blocking_decision="continue",
    stop_response_uses_only_decision_and_reason=True,
    requires_json_for_unhandled_hook=True,
    # The first PreInvocation of a turn is autorun's UserPromptSubmit; its
    # "terminate" stops the turn before the model is called (hooks reference
    # inside agy 1.5.30, "PreInvocation Contract").
    context_events_with_block_decision=frozenset({"UserPromptSubmit"}),
    hook_manifest_container_key="autorun",
    manifest_events_with_flat_handlers=frozenset(
        {
            "PreInvocation",
            "PostInvocation",
            "Stop",
        }
    ),
)

# Codex CLI: strict PreToolUse schema and compact block+reason Stop response.
# https://learn.chatgpt.com/docs/hooks
CODEX_HOOKS = CodexHookProtocol(
    "codex",
    stop_response_uses_only_decision_and_reason=True,
    # Codex is the one pre-protocol context path that emitted decision:block.
    # Its parser requires a non-empty reason and marks UserPromptSubmit or
    # PostToolUse blocked while leaving the surrounding agent loop available.
    # https://github.com/openai/codex/blob/main/codex-rs/hooks/src/engine/output_parser.rs
    # https://github.com/openai/codex/blob/main/codex-rs/hooks/src/events/user_prompt_submit.rs
    # https://github.com/openai/codex/blob/main/codex-rs/hooks/src/events/post_tool_use.rs
    context_events_with_block_decision=frozenset({"UserPromptSubmit", "PostToolUse"}),
)
NO_HOOKS = HookProtocol("none", stop_response_uses_only_decision_and_reason=True)

# OpenCode's events arrive over the daemon socket from the in-process JS
# plugin, not from an external hook command. The shim reads the Claude-shaped
# JSON (`hookSpecificOutput.permissionDecision`, falling back to root
# `decision`) and vetoes by throwing, so the base dual-shape response is the
# contract; there is no exit-code channel and no ask dialog to answer, and
# Claude's deny-blanking specialization exists only for its exit-2 stderr
# duplication, which a socket does not have.
# UserPromptSubmit: a `chat.message` hook that throws stops the prompt before
# it is saved. OpenCode 1.18.31 answers the client with HTTP 500 "Unexpected
# server error" and drops the reason, so the shim shows the reason itself, in
# a toast sent after that error's own, and puts the text back in the input.
OPENCODE_HOOKS = HookProtocol("opencode", context_events_with_block_decision=frozenset({"UserPromptSubmit"}))

# Pi's TypeScript extension consumes the shared dual-shape response in-process.
# Tool denial becomes `{ block: true, reason }`; Stop rejection is translated
# into a hidden custom continuation message after `agent_settled`.
# UserPromptSubmit: the extension sends the user's prompt from Pi's `input`
# event, whose `{ action: "handled" }` result drops it before any model
# request (Pi 1.9.0 agent-session.ts:_runInputHandlers), so a block holds it.
# The `before_agent_start` frame, which cannot stop a prompt, carries only
# prompts not credited to the user, which the cache check never holds.
PI_HOOKS = HookProtocol("pi", context_events_with_block_decision=frozenset({"UserPromptSubmit"}))


@dataclass(frozen=True, slots=True)
class StopPayloadRunningAgents:
    """One native Stop field that proves background work is still active."""

    field: str
    running_value: object
    fixture: str

    def reports_running(self, ctx: object) -> bool:
        return getattr(ctx, self.field) == self.running_value


@dataclass(frozen=True, slots=True)
class RuntimeVariant:
    """Registry-owned capability changes for a native runtime version range."""

    minimum_inclusive: tuple[int, ...]
    maximum_exclusive: tuple[int, ...] = ()
    overrides: Mapping[str, object] = field(default_factory=dict)
    install_notice: str = ""


@dataclass(frozen=True, slots=True)
class Platform:
    """Immutable specification for one AI coding CLI platform.

    Fields are grouped: identity, detection, event mapping, tool names,
    native task/checklist behavior, schema/bug applicability, install metadata.
    Hook protocol fields describe semantics rather than duplicating response or
    installer code: EventContext.respond() and validate_hook_response() consume
    response fields; install._set_gemini_family_hook_cli() consumes manifest
    fields. ``autorun.capability_snapshot`` exposes all of them read-only for
    diagnostics and harness integration.
    """

    # === Identity ===
    name: str
    display_name: str
    binary: str  # for shutil.which() probes
    #: Other executable names this harness runs under, besides ``name`` and
    #: ``binary`` (an installed process name, a wrapper). client.harness_process_names
    #: maps every one to this platform for tmux discovery and the hook's parent scan.
    process_names: tuple[str, ...] = ()
    install_flavor: str = ""

    # === Detection (used by config.detect_cli_type) ===
    detect_env_vars: tuple[str, ...] = ()
    detect_session_keys: tuple[str, ...] = ()
    # Environment keys exported to standalone child commands. Keep these
    # separate from detect_session_keys, which also contains hook-payload keys.
    standalone_session_env_vars: tuple[str, ...] = ()
    detect_event_names: frozenset[str] = field(default_factory=frozenset)
    detect_path_hints: tuple[str, ...] = ()

    # === Event normalization ===
    # Maps wire-level harness names to/from autorun's @app.on event names.
    # Empty mappings mean the harness already uses autorun's names.
    harness_cli_to_autorun_events: Mapping[str, str] = field(default_factory=dict)
    autorun_to_harness_cli_events: Mapping[str, str] = field(default_factory=dict)
    # Some harnesses expose the typed prompt only on the first model invocation.
    # These three fields describe that conversion without naming the harness in
    # payload normalization. Empty means no conversion.
    first_model_invocation_event: str = ""
    first_model_invocation_index_field: str = ""
    prompt_payload_field: str = "prompt"
    # Allowed Stop notices a native Stop schema cannot carry are queued and
    # delivered at the first supported context-injection event in this set.
    deferred_stop_notice_events: frozenset[str] = field(default_factory=frozenset)

    # === Tool name resolution (logical key → API tool_name) ===
    tool_names: Mapping[str, str] = field(default_factory=dict)

    # === Native task/checklist tools ===
    # Different harnesses expose task progress differently:
    # - Claude has first-class TaskCreate/TaskUpdate/TaskList tools.
    # - Gemini may expose tracker_* tools or one write_todos bulk state tool.
    # - Codex exposes update_plan, a checklist/progress tool, not Plan Mode.
    task_management_style: str = "none"  # "task_tools" | "bulk_todos" | "plan_checklist" | "none"
    task_create_tools: frozenset[str] = field(default_factory=frozenset)
    task_update_tools: frozenset[str] = field(default_factory=frozenset)
    task_review_tools: frozenset[str] = field(default_factory=frozenset)
    task_bulk_tools: frozenset[str] = field(default_factory=frozenset)
    task_plan_tools: frozenset[str] = field(default_factory=frozenset)
    # True when task-only enforcement needs request-local proof that a mutable
    # task tool exists. Use this only when the harness can omit the registered
    # tool and its command-hook protocol supplies no effective tool inventory;
    # unknown then fails open for task-only gates while unrelated autorun gates
    # remain active. Voluntary observed task calls are still tracked.
    task_enforcement_requires_tool_evidence: bool = False
    # The setting that turns this harness's task tools on, when they are an
    # opt-in. See TaskToolSwitch for both of its consumers.
    task_tool_switch: TaskToolSwitch | None = None
    # Host applications that run this harness with their own task list in place
    # of its task tools. See HostTaskList.
    host_task_lists: tuple[HostTaskList, ...] = ()
    # Entrypoint values for surfaces where a person types prompts, not SDK sends.
    human_prompt_entrypoints: frozenset[str] = frozenset()
    # True when a successful call to one of this harness's task tools in a main
    # session proves the tools exist for the rest of that session (a Claude
    # session on an older model has them without the switch). False where a
    # tool that worked can later be refused, as Codex Plan mode does.
    task_evidence_from_task_calls: bool = False
    # Optional provenance applied by the shared task lifecycle to records from
    # this harness's native task tools. Empty preserves caller metadata.
    task_record_source: str = ""
    # Tools whose result announces a newly spawned subagent, feeding the
    # delegation spawn ledger. The name here is the one serialized into hook
    # stdin, which is not always the one hook config matches on: Codex writes
    # `spawn_agent` and accepts `Agent` only as a matcher alias
    # (codex-rs/core/src/tools/hook_names.rs:46). Empty means this harness
    # exposes no subagent spawn autorun can observe.
    agent_spawn_tools: frozenset[str] = field(default_factory=frozenset)
    # What a spawn tool's result "status" says about the child. Running: it
    # works in the background and reports by SubagentStop. Finished: it had
    # already ended when PostToolUse fired, so no delegation can wait on it.
    # A value in neither tuple is treated as running, because ending a
    # delegation without evidence is what the Stop gate must never do.
    agent_spawn_running_results: tuple[str, ...] = ()
    agent_spawn_finished_results: tuple[str, ...] = ()
    # A captured native Stop field that proves work is still running. The
    # historical name is retained because list-valued running-agent payloads
    # were the first planned source; value semantics now also cover inverse
    # booleans such as Antigravity's fullyIdle=false.
    stop_payload_lists_running_agents: StopPayloadRunningAgents | None = None
    # SessionStart ``source`` values that mean this conversation was forked
    # from another and arrived with its history (core.resolve_conversation_role).
    # Empty where no capture shows what a fork sends.
    fork_session_start_sources: tuple[str, ...] = ()
    # The harness's own command that ends a goal a fork copied from its parent,
    # named once in the fork notice. Empty where the harness has none.
    goal_clear_command: str = ""
    # True when this harness can carry a Conductor plan whose conductor/tracks
    # files autorun merges into its own task list. Declared rather than
    # inferred from the harness name so a family member that gains Conductor
    # opts in here instead of being excluded by a string literal.
    aggregates_conductor_tasks: bool = False
    # True when this harness can deliver PreToolUse with a transcript path but
    # skip UserPromptSubmit, so an autorun policy command typed by the user
    # reaches autorun only by reading the transcript. Such a command is applied
    # after the tool call it was meant to authorize, which is why a
    # default-scope allow granted this way also needs a grace window.
    policy_commands_arrive_in_transcript: bool = False
    # True when this harness's session id is not stable across the hook calls
    # belonging to one tool invocation, so scoped-allow fingerprints key on the
    # harness name instead and parallel invocations still match each other.
    fingerprint_ignores_session_id: bool = False
    # Status values this harness's own task-update tool accepts. Guidance must
    # never name a value absent here: the AI would call it and get a hard
    # validation error instead of the action autorun offered it. Empty means
    # "unverified", which routes guidance to autorun's harness-independent
    # marker instead — safe for any harness, including ones not listed above.
    native_task_statuses: frozenset[str] = field(default_factory=frozenset)

    # Native syntax for declaring that one task waits on another, or "" when
    # this harness's task tools expose no dependency parameter. Same rule as
    # native_task_statuses above: guidance that names a parameter the harness
    # rejects costs the AI a failed call instead of the ordering autorun asked
    # for. Codex's update_plan is a flat checklist and the Gemini family's task
    # tools take a title and a status, so only Claude Code declares one.
    task_dependency_syntax: str = ""

    # === Autorun prompt commands ===
    # Autorun command handlers are registered in canonical /ar:* form. Some
    # harnesses accept additional prompt-hook spellings; dispatch normalizes any
    # listed prefix back to /ar:* before handlers run. One shared superset is
    # accepted on EVERY platform so a spelling carried over from another harness
    # still works wherever the harness lets the text reach autorun: slash-colon
    # (Claude/Gemini native), bare colon and space (Codex swallows unknown slash
    # commands before hooks see them), and the dash form ForgeCode/OpenCode
    # command files advertise because ':' is illegal in their filenames.
    # Only command_display_prefix is per-platform: rendered guidance and native
    # autocomplete keep each harness's own spelling.
    command_prefixes: tuple[str, ...] = ("/ar:", "ar:", "ar ", "/ar-", "ar-")
    command_display_prefix: str = "/ar:"
    #: Text the harness writes into the prompt event itself, for turns no one
    #: typed: a prompt starting with one of these is the harness's, never the
    #: user's (core.resolve_prompt_author). Empty where every prompt event
    #: carries typed text or the harness marks its own turns another way.
    harness_authored_prompt_prefixes: tuple[str, ...] = ()
    # One line telling a user how commands reach autorun on THIS harness, shown
    # as the header of `/ar:help`. Written in canonical /ar: form and rendered
    # through format_commands_for_cli, so the display prefix stays the only
    # place a spelling is decided.
    command_invocation_hint: str = "Type /ar:<command>; installed command files appear in completion."
    # How a user invokes an installed Agent Skill here. Claude, Qwen, and
    # Antigravity make every skill a slash command; Codex mentions it with `$`;
    # harnesses with only a model-facing skill tool are asked in words.
    skill_invocation_format: str = "/{name}"

    #: tmux_utils.tmux_detect_prompt_type recognizes this harness's prompts in
    #: a tmux capture. When False a pane running it reports the prompt state
    #: 'unknown' and is skipped by awaiting selections, since awaiting input
    #: cannot be told from mid-turn.
    tmux_prompt_state_readable: bool = False

    # === Hook capability ===
    has_hooks: bool = True
    #: The shell that runs this harness's hook command string on Windows:
    #: "posix" (Claude Code uses Git Bash: https://code.claude.com/docs/en/hooks),
    #: "powershell" (Gemini CLI: https://github.com/akitaonrails/ai-memory/issues/1484),
    #: or "none" when hooks are argv arrays in-process (the JS bridges).
    windows_hook_shell: str = "posix"
    #: Whether Windows command entries must explicitly select that shell.
    #: False for runners that select it themselves or have no shell field.
    windows_hook_shell_override: bool = False
    #: Windows-only command field, when the runner selects a separate command
    #: before handing it to COMSPEC /C (Codex rust-v0.166.0 discovery.rs:616).
    windows_hook_command_key: str = ""
    schema_type: str = "strict"  # "strict" | "permissive" | "none"
    # Native protocol identity and the smallest per-harness differences used by
    # the shared response builder and manifest translator.
    hook_protocol: HookProtocol = CLAUDE_HOOKS
    # Native support is not the same as installed ownership. A hook with no
    # autorun handler costs a subprocess per event and can still fail, so the
    # installer registers only the explicit handled subset.
    native_hook_events: frozenset[str] = field(default_factory=frozenset)
    installed_hook_events: frozenset[str] = field(default_factory=frozenset)
    # Native events the shared Gemini template has no entry for, each mapped
    # to an installed event whose handler group it reuses: Qwen Code fires
    # SubagentStop (https://github.com/QwenLM/qwen-code/blob/main/docs/users/features/hooks.md)
    # and the template, written for Gemini CLI, has no such event.
    cloned_hook_events: Mapping[str, str] = field(default_factory=dict)
    # Tool-argument names a harness uses in place of the canonical ones
    # policies read (native -> canonical). Antigravity's are PascalCase.
    tool_input_aliases: Mapping[str, str] = field(default_factory=dict)

    # === Bug workaround applicability ===
    has_exit2_workaround: bool = False  # Claude https://github.com/anthropics/claude-code/issues/4669
    drops_additional_context: bool = False  # Claude https://github.com/anthropics/claude-code/issues/18534
    # TaskCreate/Get/Update/List can be gated off at process start, or
    # unregistered mid-session:
    #   https://github.com/anthropics/claude-code/issues/80305
    #   https://github.com/anthropics/claude-code/issues/80401
    # Declared here rather than compared as a name so a new harness in an
    # affected family inherits the workaround by adding a registry row, the way
    # every other capability does.
    gates_mutable_task_tools: bool = False
    #: Environment variables carrying THIS harness's own version, highest
    #: confidence first. Empty means no reliable source is known, which is a
    #: first-class answer: `config.harness_version` returns None and
    #: version-ranged workarounds fall back to their pre-range behavior.
    #:
    #: REQUIREMENT: register a variable only when it is documented to report
    #: the harness's own version. `CLAUDE_AGENT_SDK_VERSION` is present in a
    #: Claude session and looks usable, but it reports the Agent SDK's version,
    #: not the CLI build that a workaround is described against. Enforced by
    #: test_harness_version_resolution.py.
    version_env_vars: tuple = ()

    # === Hook response capability metadata ===
    supports_additional_context_events: frozenset[str] = field(default_factory=frozenset)
    unsupported_response_fields_by_event: Mapping[str, frozenset[str]] = field(default_factory=dict)

    # === Install metadata ===
    # False keeps an archived/legacy integration available through its explicit
    # CLI flag without selecting it during the default maintained-harness install.
    install_by_default: bool = True
    # An exclusive upper bound for this integration's proven runtime contract.
    # Empty means no upper bound is known. The installer probes `<binary>
    # --version` before writing when this is set and refuses incompatible or
    # unreadable runtimes instead of publishing dead hooks.
    runtime_version_max_exclusive: tuple[int, ...] = ()
    # Versioned capability changes are data, not installer name branches. The
    # installer resolves one matching row and replaces only these declared
    # fields before choosing steps and reporting enforcement.
    runtime_variants: tuple[RuntimeVariant, ...] = ()
    config_dir: str = ""
    # Env vars the harness itself documents as relocating its config root
    # (e.g. CODEX_HOME). install.platform_config_dir() honors them between the
    # CONFIG["harness_config_dirs"] override and the config_dir default.
    config_dir_env_vars: tuple[str, ...] = ()
    # Subdirectory to append when the env var above names a PARENT rather than
    # the config dir itself, as XDG_CONFIG_HOME does. Empty means the variable
    # already holds the config dir (CODEX_HOME, CLAUDE_CONFIG_DIR, ...).
    config_dir_env_var_subdir: str = ""
    # Directories the harness itself prefers over ``config_dir`` when they
    # exist, in its own order; the first existing one is the base. Consulted
    # after the environment variables and before ``config_dir``. ForgeCode
    # reads ~/forge when it exists and ~/.forge otherwise.
    config_dirs_preferred_when_present: tuple[str, ...] = ()
    # Roots an earlier release wrote to that no current step targets. The
    # retirement sweep reads them so an owned tree left on an old route is
    # decided (kept with a reason, or retired) instead of sitting outside every
    # swept root forever. A root that is also the active base (ForgeCode's
    # ~/.forge when ~/forge is absent) is written and claimed, not retired.
    retired_config_dirs: tuple[str, ...] = ()
    template_dir: str | None = None
    hooks_path_var: str = ""
    extension_manifest_name: str = "gemini-extension.json"
    extension_hooks_at_root: bool = False
    generates_toml_commands: bool = True
    list_cmd: tuple[str, ...] = ()
    app_bundle_ids: tuple[str, ...] = ()
    app_paths: tuple[str, ...] = ()

    # === Agent memory file ===
    # Harness-global instructions file that the harness injects into every
    # session. autorun rents one sentinel-delimited region inside it and never
    # touches the surrounding user content. Empty memory_filename means the
    # harness has no such file and the shared installer skips it.
    #
    # Content is per-harness by design: guidance that names Claude Code's
    # compaction behavior is false for Codex, so each platform points at its own
    # template rather than sharing one body.
    memory_filename: str = ""
    # Template path relative to the plugin's src/autorun/ directory.
    memory_template: str = ""
    memory_workaround_flag: str = ""
    # True only when the harness's own documentation describes direct discovery
    # of the shared ~/.agents/skills root. This is factual capability data, not
    # a preference: install.resolve_skill_routes() turns it plus the user's
    # --skill-placement value into one route per harness, so a harness that
    # cannot read the shared root never has `auto` point there.
    loads_shared_agents_skills: bool = False
    # Where skills go when this harness does not take the shared-root route.
    # A SkillRoute rather than another path fragment, so "packages its skills"
    # and "has no native route" are distinguishable; see SkillRoute.
    native_skills: SkillRoute = field(default_factory=NoNativeSkillRoute)
    # Every root this harness READS skills from, beyond the shared
    # ~/.agents/skills root that loads_shared_agents_skills already covers.
    # Deliberately separate from native_skills: writing and reading are
    # different questions, and collapsing them is what hid Gemini's
    # ~/.gemini/skills and Qwen's ~/.qwen/skills from duplicate detection.
    # Same route classes, because "a directory holding skills" is one concept.
    skill_search_routes: tuple[SkillRoute, ...] = ()
    # Stable slug for the sentinel pair. Changing it orphans blocks already
    # written into users' files, which uninstall would then fail to remove.
    memory_sentinel_slug: str = ""

    # === Uninstall metadata ===
    # Uninstall is declared beside install so the two cannot drift. A harness
    # that materializes extensions needs both fields: the CLI owns its own
    # registry, so deleting the directory without telling it leaves a dangling
    # entry in `<cli> extensions list`; and the CLI may be gone by uninstall
    # time, so the directory must be removable without it.
    #
    # Subdirectory of config_dir holding installed extensions. Empty means the
    # harness has no extension directory of its own — Claude installs through
    # `claude plugin`, ForgeCode is template-only.
    extensions_subdir: str = ""
    # argv template that removes one installed unit. "{name}" is substituted
    # with the extension name.
    uninstall_cmd: tuple[str, ...] = ()


# === Registry ==============================================================
# Module-level dict — declaration order = detection priority.
PLATFORMS: dict[str, Platform] = {}

CUSTOM_HARNESS_FLAVOR_ALIASES = {
    "claude": "claude",
    "gemini": "gemini",
    "qwen": "qwen",
    "codex": "codex",
    "agy": "antigravity",
    "antigravity": "antigravity",
}
CUSTOM_HARNESS_FLAVOR_ORDER = ("claude", "gemini", "qwen", "antigravity", "agy", "codex")
CUSTOM_HARNESS_SPEC_FORMAT = "name=flavor:binary:config_dir[::display]"


def custom_harness_spec_help() -> str:
    """Return parser help for custom harness specs from one shared source."""
    flavors = "|".join(CUSTOM_HARNESS_FLAVOR_ORDER)
    return (
        "Custom harness target. Use with --install --custom-harness SPEC to "
        "install, or --status --custom-harness SPEC to inspect.\n"
        f"SPEC format: {CUSTOM_HARNESS_SPEC_FORMAT}; "
        f"flavor: {flavors} (agy is an alias for antigravity); "
        "binary is the CLI executable; config_dir is the harness config root; "
        "display is optional. Use ::display as the unambiguous separator. "
        "Repeat for multiple targets. The claude flavor installs the portable "
        "markdown commands + AGENTS.md bundle (no hooks). Persistent targets "
        "can be declared in CONFIG['custom_harnesses'] with the same SPEC "
        "format; a CLI spec overrides a config spec with the same name."
    )


def register(platform: Platform) -> Platform:
    """Click/Typer-style helper: register a Platform, return it for chaining."""
    if platform.name in PLATFORMS:
        raise ValueError(f"Platform {platform.name!r} already registered")
    PLATFORMS[platform.name] = platform
    return platform


# === Tool-name tables ======================================================
# Kept inline so PLATFORMS and core.CLI_TOOL_NAMES stay in lockstep.
_CLAUDE_TOOLS = {
    "grep": "Grep",
    "glob": "Glob",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "bash": "Bash",
    "ls": "LS",
    "task_create": "TaskCreate",
    "task_update": "TaskUpdate",
    "task_list": "TaskList",
    "task_progress": "TaskUpdate",
    "task_title": "subject",
    "task_id_param": "taskId",
    # The tool the model launches an autorun command document with, read by
    # plugins.deny_model_launch_of_user_only_command. Only Claude Code runs
    # command documents as skills; "" elsewhere means no such tool.
    "skill": "Skill",
}

_GEMINI_TOOLS = {
    "skill": "",
    "grep": "grep_search",
    "glob": "glob",
    "read": "read_file",
    "write": "write_file",
    "edit": "replace",
    "bash": "run_shell_command",
    "ls": "list_directory",
    "task_create": "tracker_create_task",
    "task_update": "tracker_update_task",
    "task_list": "tracker_list_tasks",
    "task_progress": "write_todos",
    "task_title": "title",
    "task_id_param": "id",
}

_ANTIGRAVITY_TOOLS = {
    **_GEMINI_TOOLS,
    "grep": "grep_search",
    "glob": "find_by_name",
    "read": "view_file",
    "write": "write_to_file",
    "edit": "replace_file_content",
    "bash": "run_command",
    "ls": "list_dir",
    # Antigravity 2.0 documents no checklist/task CRUD tool. These values are
    # prose fallbacks for shared guidance, not invented API tool identifiers.
    "task_create": "autorun task markers",
    "task_update": "autorun task markers",
    "task_list": "autorun task status",
    "task_progress": "autorun task markers",
    "task_title": "task title",
    "task_id_param": "task id",
}

# OpenCode's model-facing tool ids are lowercase (probed against 1.18.13; the
# shim forwards `input.tool` verbatim in PreToolUse frames). todowrite/todoread
# are its todo-list tools; they matter only once the shim sends PostToolUse,
# so verify them live when that lands.
_OPENCODE_TOOLS = {
    "skill": "",
    "grep": "grep",
    "glob": "glob",
    "read": "read",
    "write": "write",
    "edit": "edit",
    "bash": "bash",
    "ls": "list",
    "task_create": "todowrite",
    "task_update": "todowrite",
    "task_list": "todoread",
    "task_progress": "todowrite",
    "task_title": "content",
    "task_id_param": "id",
}

# Pi's built-ins are lowercase and include first-class grep/find/ls tools.
# Autorun's extension registers Claude-shaped Task* tools, so guidance uses
# their actual model-facing names and JSON-schema fields.
_PI_TOOLS = {
    "skill": "",
    "grep": "grep",
    "glob": "find",
    "read": "read",
    "write": "write",
    "edit": "edit",
    "bash": "bash",
    "ls": "ls",
    "task_create": "TaskCreate",
    "task_update": "TaskUpdate",
    "task_list": "TaskList",
    "task_progress": "TaskUpdate",
    "task_title": "subject",
    "task_id_param": "taskId",
}

# Codex hook events use Claude-like shell/edit matcher names, but the current
# Codex model-facing tool surface does not expose Claude-style Grep/Glob/Read/
# Write tools. Keep suggestions pointed at the shell inspection/search commands
# and apply_patch path Codex can actually use.
# Qwen's own checklist tool is todo_write; the tracker_* names it shares with
# Gemini need experimental flags, so guidance names todo_write.
_QWEN_TOOLS = dict(_GEMINI_TOOLS, task_progress="todo_write")

_CODEX_TOOLS = dict(_CLAUDE_TOOLS)
_CODEX_TOOLS.update(
    {
        "grep": "`rg -n` shell search",
        "glob": "`rg --files` shell listing",
        "read": "shell file inspection",
        "write": "apply_patch",
        "edit": "apply_patch",
        "task_progress": "update_plan",
        "skill": "",
    }
)


# === Platform definitions ==================================================
# IMPORTANT: order matters for detection priority. Claude is the default
# fallback (registered first so the canonical Claude data structures exist
# first; detection_platforms() filters it out).

CLAUDE = register(
    Platform(
        name="claude",
        display_name="Claude Code",
        binary="claude",
        # Claude Code's installed process name, and the happy wrapper and its
        # development build, which run Claude Code inside them.
        process_names=("claude-code", "happy", "happy-dev"),
        command_invocation_hint="Type /ar to autocomplete, or /ar:<command> directly.",
        # Claude Code runs the prompt hook for background-task notifications,
        # subagent hand-backs and messages from other sessions, and wraps each
        # in one of these. T3 Code marks the prompts it sends for another agent
        # or a scheduled task "[T3 Code: the agent in T3 thread ..." and
        # "[T3 Code: scheduled task ..." (464 and 197 of 2,988 t3-code prompts
        # in this project's transcripts, 2026-12-10); a typed one has no mark.
        harness_authored_prompt_prefixes=(
            "<task-notification>", "<agent-message ", "<cross-session-message ", "[T3 Code: ",
        ),
        standalone_session_env_vars=("CLAUDE_SESSION_ID",),
        # Checked after every other platform's payload signals and before the
        # environment: Claude is the default, but its own transcript path
        # outranks a variable inherited from a parent harness.
        detect_path_hints=(".claude", "/claude/"),
        tmux_prompt_state_readable=True,
        has_hooks=True,
        schema_type="strict",
        hook_protocol=CLAUDE_HOOKS,
        has_exit2_workaround=True,
        drops_additional_context=True,
        gates_mutable_task_tools=True,
        config_dir="~/.claude/",
        config_dir_env_vars=("CLAUDE_CONFIG_DIR",),
        template_dir=None,  # hooks live at plugin root
        hooks_path_var="${CLAUDE_PLUGIN_ROOT}",
        # No dedicated install function: Claude is installed inline through the
        # marketplace and plugin cache. This declared "_install_for_claude" for
        # a function nobody wrote, and capability_snapshot published it.
        skill_search_routes=(ConfigDirSkills("skills"),),
        memory_filename="CLAUDE.md",
        memory_template="claude_template/CLAUDE.md",
        memory_workaround_flag=(
            "AUTORUN_BUG_CLAUDE_CODE_NO_TOKEN_COUNT_FOR_HOOKS_BUG_54673_"
            "WORKAROUND_ENABLED"
        ),
        memory_sentinel_slug="claude-memory-md",
        # The installed plugin already exposes its skills. A second global copy
        # under ~/.claude/skills is also scanned by OpenCode, which then races
        # it by name against any skill in ~/.agents/skills, a root autorun
        # writes only under --skill-placement both.
        native_skills=PluginPackageSkills(),
        list_cmd=("claude", "plugin", "list"),
        app_bundle_ids=("com.anthropic.claudefordesktop",),
        app_paths=("/Applications/Claude.app",),
        tool_names=_CLAUDE_TOOLS,
        task_management_style="task_tools",
        task_create_tools=frozenset({"TaskCreate"}),
        task_update_tools=frozenset({"TaskUpdate"}),
        agent_spawn_tools=frozenset({"Agent", "Task"}),
        # "async_launched" from a live claude -p fan-out, 2026-08-05
        # (tests/test_delegation_ledger.py SPAWN_RESULT_STRUCTURED). The shape
        # of a synchronous Agent result is not captured, so nothing is
        # declared finished.
        agent_spawn_running_results=("async_launched",),
        # --fork-session (https://code.claude.com/docs/en/hooks, SessionStart
        # source). What a desktop side chat sends is not captured.
        fork_session_start_sources=("fork",),
        goal_clear_command="/goal clear",
        # TaskUpdate declares addBlockedBy and addBlocks.
        task_dependency_syntax="{task_update}({task_id_param}=N, addBlockedBy=[M])",
        task_review_tools=frozenset({"TaskList", "TaskGet"}),
        # Claude Code 2.1.268+ offers the task tools only to Claude 3.x, Opus
        # 4.0-4.7, Sonnet 4.0-4.6 and Haiku 4.5 unless the switch below is on
        # (2.1.233 began with Opus 4.8, Sonnet 5 and Fable 5), and no hook input
        # lists the session's tools. Without the switch the tools may be
        # missing, so task-only gates wait for evidence instead of demanding
        # them. Subagents follow the parent session.
        # https://code.claude.com/docs/en/tools-reference (Task tool availability)
        task_enforcement_requires_tool_evidence=True,
        task_evidence_from_task_calls=True,
        task_tool_switch=TaskToolSwitch(
            settings_file="settings.json",
            settings_path=("env", "CLAUDE_CODE_ENABLE_TODO_TOOLS"),
            value="1",
            source="https://code.claude.com/docs/en/env-vars",
            env="CLAUDE_CODE_ENABLE_TODO_TOOLS",
            # =0 selects the legacy TodoWrite engine instead of the Task tools.
            env_off=("CLAUDE_CODE_ENABLE_TASKS",),
        ),
        # T3 Code sets CLAUDE_CODE_ENTRYPOINT=t3-code (t3code
        # apps/server/src/provider/Drivers/ClaudeHome.ts:80) and marks its
        # automated prompts with "[T3 Code: " (harness_authored_prompt_prefixes).
        human_prompt_entrypoints=frozenset({"cli", "claude-desktop", "t3-code"}),
        # The Claude desktop app's Code tab shows mcp__ccd_turn__update_plan as
        # the session's task list and tells the model to use it in place of
        # TaskCreate/TaskUpdate/TaskList/TaskGet and not to search for them.
        host_task_lists=(
            HostTaskList(
                entrypoint_env="CLAUDE_CODE_ENTRYPOINT",
                entrypoint="claude-desktop",
                tools_env="CLAUDE_CODE_TERMINAL_MCP_TOOLS",
                tool_prefix="mcp__ccd_turn__",
                tool="mcp__ccd_turn__update_plan",
                source=(
                    "claude process environment of a desktop Code-tab session, "
                    "2026-11-16: desktop app 5.11492.5, Claude Code 2.1.325, "
                    "CLAUDE_CODE_TERMINAL_MCP_TOOLS=mcp__ccd_turn__wrap_up; "
                    "2026-11-17: a desktop Code-tab session (Claude Code "
                    "2.1.326) with the same variables, CLAUDE_CODE_ENABLE_TASKS=1 "
                    "and CLAUDE_CODE_ENABLE_TODO_TOOLS=1 had working "
                    "TaskCreate/TaskUpdate and no mcp__ccd_turn__ tool, so the "
                    "variables do not prove the tool; other desktop sessions "
                    "called it (9 of 15 recent ones)"
                ),
            ),
        ),
        # Verified against the live tool: TaskUpdate rejects anything else with
        # InputValidationError ('expected one of "pending"|"in_progress"|
        # "completed" ... expected "deleted"'). Notably absent: "delegated",
        # which autorun tracks internally but Claude Code's tool cannot set.
        native_task_statuses=frozenset({"pending", "in_progress", "completed", "deleted"}),
        supports_additional_context_events=frozenset({"UserPromptSubmit", "PostToolUse"}),
        # event maps left empty: Claude events are canonical (identity).
        autorun_to_harness_cli_events={
            "PreToolUse": "PreToolUse",
            "PostToolUse": "PostToolUse",
            "UserPromptSubmit": "UserPromptSubmit",
            "Stop": "Stop",
            "SessionStart": "SessionStart",
            "SessionEnd": "SessionEnd",
            "BeforeModel": "BeforeModel",
            "AfterModel": "AfterModel",
            # https://code.claude.com/docs/en/hooks#permissionrequest-decision-control
            "PermissionRequest": "PermissionRequest",
        },
    )
)


# Google retired the standalone Gemini CLI on 2026-06-18 for free, Pro, and
# Ultra personal accounts, consolidating on Antigravity CLI (`agy`). Enterprise
# Gemini Code Assist licences and paid API keys still run the old binary, which
# is why this entry stays and why install_by_default is False. The QWEN and
# ANTIGRAVITY entries carry the live traffic; Qwen Code is itself a fork of
# Gemini CLI v0.8.2, which is why all three share these event names.
GEMINI = register(
    Platform(
        name="gemini",
        # Installed @google/gemini-cli/bundle/chunk-AWR3APYV.js:
        # getShellConfiguration:245754-245781 selects PowerShell on Windows;
        # executeCommandHook:357022 uses it without a hookConfig.shell override.
        windows_hook_shell="powershell",
        display_name="Legacy Gemini CLI",
        binary="gemini",
        install_by_default=False,
        detect_env_vars=("GEMINI_SESSION_ID", "GEMINI_PROJECT_DIR", "GEMINI_CLI"),
        # Not the generic "session_id": every harness's hook payload carries
        # it, and this entry is checked before codex/qwen/pi path hints, so it
        # classified every untagged payload as gemini.
        detect_session_keys=("GEMINI_SESSION_ID", "sessionId"),
        standalone_session_env_vars=("GEMINI_SESSION_ID",),
        detect_event_names=frozenset(
            {
                "BeforeTool",
                "AfterTool",
                "BeforeAgent",
                "AfterAgent",
                "BeforeModel",
                "AfterModel",
                "BeforeToolSelection",
            }
        ),
        # "/gemini/": a harness home moved by its environment variable.
        detect_path_hints=(".gemini", "/gemini/"),
        harness_cli_to_autorun_events={
            "BeforeTool": "PreToolUse",
            "AfterTool": "PostToolUse",
            "BeforeAgent": "UserPromptSubmit",
            "AfterAgent": "Stop",
            "SessionStart": "SessionStart",
            "SessionEnd": "SessionEnd",
            "BeforeModel": "BeforeModel",
            "AfterModel": "AfterModel",
            "PreCompress": "PreCompress",
        },
        autorun_to_harness_cli_events={
            "PreToolUse": "BeforeTool",
            "PostToolUse": "AfterTool",
            "UserPromptSubmit": "BeforeAgent",
            "Stop": "AfterAgent",
            "SessionStart": "SessionStart",
            "SessionEnd": "SessionEnd",
            "BeforeModel": "BeforeModel",
            "AfterModel": "AfterModel",
        },
        has_hooks=True,
        schema_type="permissive",
        hook_protocol=GEMINI_HOOKS,
        installed_hook_events=frozenset(
            {"SessionStart", "BeforeAgent", "BeforeTool", "AfterAgent", "AfterTool", "PreCompress"}
        ),
        has_exit2_workaround=False,
        drops_additional_context=False,
        config_dir="~/.gemini/",
        template_dir="gemini_template",
        hooks_path_var="${extensionPath}",
        skill_search_routes=(ConfigDirSkills("skills"),),
        # https://geminicli.com/docs/cli/using-agent-skills/ — Gemini's
        # discovery tiers include the shared ~/.agents/skills root, so the
        # extension copy is a duplicate rather than the only route.
        loads_shared_agents_skills=True,
        list_cmd=("gemini", "extensions", "list"),
        native_skills=ExtensionSkills("extensions"),
        extensions_subdir="extensions",
        uninstall_cmd=("gemini", "extensions", "uninstall", "{name}"),
        tool_names=_GEMINI_TOOLS,
        task_management_style="bulk_todos",
        task_create_tools=frozenset({"task_create", "tracker_create_task"}),
        aggregates_conductor_tasks=True,
        task_update_tools=frozenset({"task_update", "tracker_update_task"}),
        task_review_tools=frozenset(
            {
                "task_list",
                "tracker_list_tasks",
                "task_get",
                "tracker_get_task",
            }
        ),
        task_bulk_tools=frozenset({"write_todos"}),
        # Gemini CLI 0.36.0+ offers write_todos only when the model is an
        # explicit Gemini 2.x, and the default model alias `auto` is not; the
        # tracker_* tools sit behind experimental.taskTracker (default off).
        # No setting guarantees either, and hooks do not list tools.
        # https://github.com/google-gemini/gemini-cli/pull/22442
        task_enforcement_requires_tool_evidence=True,
        task_evidence_from_task_calls=True,
        supports_additional_context_events=frozenset(
            {
                "SessionStart",
                "UserPromptSubmit",
                "PostToolUse",
            }
        ),
    )
)


ANTIGRAVITY = register(
    Platform(
        name="antigravity",
        # Installed Agy is native Go, not Gemini's JS runner. /opt/homebrew/bin/agy
        # retains command_hook_executor.go:43 (sh -c on macOS) and the
        # hooks.pb.go:1512-1544 CommandHook schema, which has no shell field.
        # The Windows branch is compiled out of this macOS binary.
        windows_hook_shell="powershell",
        tool_input_aliases={
            "CommandLine": "command",
            "TargetFile": "file_path",
            "CodeContent": "content",
            "ReplacementContent": "new_string",
            "TargetContent": "old_string",
        },
        display_name="Google Antigravity",
        binary="agy",
        detect_env_vars=(
            "ANTIGRAVITY_SESSION_ID",
            "ANTIGRAVITY_PROJECT_DIR",
            "AGY_SESSION_ID",
        ),
        detect_session_keys=("ANTIGRAVITY_SESSION_ID", "AGY_SESSION_ID"),
        standalone_session_env_vars=(
            "ANTIGRAVITY_SESSION_ID",
            "AGY_SESSION_ID",
        ),
        # Native event names overlap Claude and therefore cannot identify Agy alone.
        detect_event_names=frozenset(),
        detect_path_hints=(".antigravity", ".gemini/antigravity", ".gemini/antigravity-cli"),
        harness_cli_to_autorun_events={
            "SessionStart": "SessionStart",
            # Agy's Invocation names are model lifecycle hooks, not tool hooks:
            # PostToolUse remains PostToolUse while PostInvocation is AfterModel.
            # https://www.antigravity.google/docs/hooks
            "PreToolUse": "PreToolUse",
            "PostToolUse": "PostToolUse",
            "PreInvocation": "BeforeModel",
            "PostInvocation": "AfterModel",
            "Stop": "Stop",
        },
        autorun_to_harness_cli_events={
            "SessionStart": "SessionStart",
            "PreToolUse": "PreToolUse",
            "PostToolUse": "PostToolUse",
            "BeforeModel": "PreInvocation",
            "AfterModel": "PostInvocation",
            "Stop": "Stop",
        },
        first_model_invocation_event="PreInvocation",
        first_model_invocation_index_field="invocationNum",
        prompt_payload_field="lastUserInput",
        deferred_stop_notice_events=frozenset(
            {"SessionStart", "UserPromptSubmit", "BeforeModel"}
        ),
        stop_payload_lists_running_agents=StopPayloadRunningAgents(
            field="fully_idle",
            running_value=False,
            fixture="hook_contracts/antigravity-1.1.12-hook-output.json",
        ),
        has_hooks=True,
        schema_type="permissive",
        hook_protocol=ANTIGRAVITY_HOOKS,
        native_hook_events=frozenset(
            {
                "SessionStart",
                "PreToolUse",
                "PostToolUse",
                "PreInvocation",
                "PostInvocation",
                "Stop",
            }
        ),
        installed_hook_events=frozenset(
            {"SessionStart", "PreToolUse", "PostToolUse", "PreInvocation", "Stop"}
        ),
        has_exit2_workaround=False,
        drops_additional_context=False,
        # Agy 1.1.7 materializes native plugins and its import receipt under
        # ~/.gemini/config.  ~/.gemini/antigravity-cli remains a runtime/log
        # location and therefore stays only in detection hints — and in the
        # retirement sweep, because the install.py lifecycle (2026-07-09 to
        # 2026-08-08) also materialized the bundle under
        # ~/.gemini/antigravity-cli/plugins/<plugin>.
        config_dir="~/.gemini/config/",
        retired_config_dirs=("~/.gemini/antigravity-cli/",),
        template_dir="gemini_template",
        hooks_path_var="${extensionPath}",
        extension_manifest_name="plugin.json",
        extension_hooks_at_root=True,
        skill_search_routes=(HomeDirSkills(".gemini/config/skills"),),
        # ~/.gemini/config/AGENTS.md is one of Antigravity's documented global
        # rules files (https://antigravity.google/docs/rules).
        memory_filename="AGENTS.md",
        memory_template="antigravity_template/AGENTS.md",
        memory_sentinel_slug="antigravity-agents-md",
        list_cmd=("agy", "plugin", "list"),
        native_skills=ExtensionSkills("plugins"),
        extensions_subdir="plugins",
        uninstall_cmd=("agy", "plugin", "uninstall", "{name}"),
        tool_names=_ANTIGRAVITY_TOOLS,
        task_management_style="none",
        supports_additional_context_events=frozenset(
            {"SessionStart", "BeforeModel", "AfterModel"}
        ),
        app_bundle_ids=("com.google.antigravity",),
        app_paths=("/Applications/Antigravity.app",),
    )
)


QWEN = register(
    Platform(
        name="qwen",
        # Qwen 0.21.15 chunks/chunk-L7RG5PVT.js:45431-45466 defaults to
        # cmd.exe/Git Bash; getShellConfigForHook:129811-129828 honors shell.
        windows_hook_shell="powershell",
        windows_hook_shell_override=True,
        display_name="Qwen Code",
        binary="qwen",
        detect_env_vars=("QWEN_SESSION_ID", "QWEN_PROJECT_DIR", "QWEN_CODE"),
        detect_session_keys=("QWEN_SESSION_ID",),
        standalone_session_env_vars=("QWEN_SESSION_ID",),
        # Native event names overlap Claude and therefore cannot identify Qwen alone.
        detect_event_names=frozenset(),
        detect_path_hints=(".qwen", "/qwen/"),
        harness_cli_to_autorun_events={"PreCompact": "PreCompress"},
        autorun_to_harness_cli_events={
            "PreToolUse": "PreToolUse",
            "PostToolUse": "PostToolUse",
            "UserPromptSubmit": "UserPromptSubmit",
            "Stop": "Stop",
            "SessionStart": "SessionStart",
            "SessionEnd": "SessionEnd",
            "PreCompress": "PreCompact",
            "SubagentStop": "SubagentStop",
            "PermissionRequest": "PermissionRequest",
        },
        has_hooks=True,
        schema_type="permissive",
        hook_protocol=QWEN_HOOKS,
        cloned_hook_events={"SubagentStop": "Stop"},
        has_exit2_workaround=False,
        drops_additional_context=False,
        config_dir="~/.qwen/",
        config_dir_env_vars=("QWEN_HOME",),
        template_dir="gemini_template",
        hooks_path_var="${extensionPath}",
        skill_search_routes=(ConfigDirSkills("skills"),),
        # Qwen Code's Storage.getUserSkillsDirs() maps
        # SKILL_PROVIDER_CONFIG_DIRS = [".qwen", ".agents"] over os.homedir(),
        # so ~/.agents/skills is a user-scope discovery root alongside
        # ~/.qwen/skills (verified in the shipped 0.21.1 bundle; upstream
        # https://github.com/QwenLM/qwen-code/issues/2042, closed completed 2026-03-03).
        loads_shared_agents_skills=True,
        list_cmd=("qwen", "extensions", "list"),
        # Declared alongside loads_shared_agents_skills on purpose. The two are
        # a capability and a fact, not a contradiction: `auto` resolves to
        # exactly one route (the shared root, because Qwen reads it), and this
        # field says where a native copy goes when one is actually needed —
        # under `--skill-placement native`/`both`, or as the per-name fallback
        # when something that is not a loadable skill blocks the shared route.
        #
        # Retiring the field was tried and reverted: it made a blocked name
        # reach Qwen by no route at all, silently dropping that skill. The
        # duplicate exposure that prompted it had a different cause —
        # `if shared_conflicts: include_skills = True` republished *every*
        # skill of *every* plugin natively after a single collision — and that
        # is fixed per name. A user-authored loadable skill on the shared root
        # no longer triggers the fallback at all: Qwen already sees the user's
        # copy, so a native copy would list the name twice
        # (skills.skill_plan's visible_via_shared).
        native_skills=ExtensionSkills("extensions"),
        generates_toml_commands=False,
        extensions_subdir="extensions",
        uninstall_cmd=("qwen", "extensions", "uninstall", "{name}"),
        tool_names=_QWEN_TOOLS,
        task_management_style="bulk_todos",
        task_create_tools=GEMINI.task_create_tools,
        task_update_tools=GEMINI.task_update_tools,
        task_review_tools=GEMINI.task_review_tools,
        # Qwen's own checklist tool is todo_write (shown as TodoList); the
        # task_* tools need experimental.agentTeam. Since 0.24.0 todo_write is
        # registered only with tools.todoWrite.enabled, which the installer
        # sets unless the user did. Qwen's hooks cannot report tools.
        # https://github.com/QwenLM/qwen-code/pull/10645
        task_bulk_tools=GEMINI.task_bulk_tools | {"todo_write"},
        # Evidence is the setting itself, read from Qwen's settings files
        # (core.task_tools_proven_by_settings), or a task call this session
        # made; without either, fail open.
        task_enforcement_requires_tool_evidence=True,
        task_evidence_from_task_calls=True,
        task_tool_switch=TaskToolSwitch(
            settings_file="settings.json",
            settings_path=("tools", "todoWrite", "enabled"),
            value=True,
            source="https://github.com/QwenLM/qwen-code/pull/10645",
        ),
        supports_additional_context_events=GEMINI.supports_additional_context_events,
    )
)


CODEX = register(
    Platform(
        name="codex",
        windows_hook_shell="powershell",
        windows_hook_command_key="commandWindows",
        display_name="Codex CLI",
        binary="codex",
        detect_env_vars=(
            "CODEX_THREAD_ID",
            "CODEX_SESSION_ID",
            "CODEX_PROJECT_DIR",
        ),
        detect_session_keys=("CODEX_THREAD_ID", "CODEX_SESSION_ID"),
        standalone_session_env_vars=("CODEX_THREAD_ID", "CODEX_SESSION_ID"),
        detect_path_hints=(".codex", "/codex/"),
        has_hooks=True,
        schema_type="strict",  # same JSON schema as Claude Code
        hook_protocol=CODEX_HOOKS,
        has_exit2_workaround=False,  # exit 0 + JSON deny works
        drops_additional_context=False,
        config_dir="~/.codex/",
        config_dir_env_vars=("CODEX_HOME",),
        template_dir=None,  # user-level install at ~/.codex/hooks.json
        hooks_path_var="${PLUGIN_ROOT}",  # ${CLAUDE_PLUGIN_ROOT} also set as compat
        skill_search_routes=(ConfigDirSkills("skills"),),
        memory_filename="AGENTS.md",
        memory_template="codex_template/AGENTS.md",
        # Skills ship inside the Codex plugin (~/plugins/<name>/skills). Codex
        # also scans $HOME/.agents/skills (learn.chatgpt.com/docs/build-skills),
        # so a user's own skill there wins its name and the packaged copy is
        # withheld rather than listed twice (skills.skill_plan).
        native_skills=PluginPackageSkills(_codex_plugin_package_dir),
        loads_shared_agents_skills=True,
        # Predates the shared installer; keep the slug so uninstall still finds
        # blocks written by earlier autorun versions.
        memory_sentinel_slug="codex-agents-md",
        list_cmd=("codex", "plugin", "list"),
        app_bundle_ids=("com.openai.codex",),
        app_paths=("/Applications/Codex.app",),
        tool_names=_CODEX_TOOLS,
        task_management_style="plan_checklist",
        task_plan_tools=frozenset({"update_plan"}),
        # Codex 0.152.0+ registers update_plan only with this setting
        # (openai/codex#41744). The installer turns it on so checklists work,
        # but Plan mode still rejects the tool and hooks cannot see the mode,
        # so it is never evidence and task-only gates stay off on Codex.
        task_tool_switch=TaskToolSwitch(
            settings_file="config.toml",
            settings_path=("tools", "update_plan", "enabled"),
            value=True,
            source="https://github.com/openai/codex/pull/41744",
            proves_tools=False,
        ),
        # Codex command-hook stdin exposes permission policy, not the current
        # collaboration mode or effective tool list. update_plan is absent on
        # some desktop surfaces and rejected in Plan mode, so assuming it is
        # callable can deadlock the next unrelated tool behind an impossible
        # checklist-only denial.
        task_enforcement_requires_tool_evidence=True,
        agent_spawn_tools=frozenset({"spawn_agent"}),
        # codex-rs core/src/tools/handlers/multi_agents_tests.rs:257.
        agent_spawn_running_results=("spawned",),
        policy_commands_arrive_in_transcript=True,
        # T3 Code's agent-to-agent and scheduled-task prompts, seen in Codex
        # rollouts as "[T3 Code: the agent in T3 thread ... sent this message".
        harness_authored_prompt_prefixes=("[T3 Code: ",),
        fingerprint_ignores_session_id=True,
        command_display_prefix="ar:",
        command_invocation_hint=(
            "Type /ar:<command>. Codex keeps its own slash menu closed, so a "
            "leading slash never reaches autorun; skills answer to $name."
        ),
        skill_invocation_format="${name}",
        supports_additional_context_events=frozenset(
            {
                "SessionStart",
                "UserPromptSubmit",
                "PostToolUse",
                "SubagentStart",
            }
        ),
        unsupported_response_fields_by_event={
            "PreToolUse": frozenset(
                {
                    "continue",
                    "stopReason",
                    "suppressOutput",
                    "permissionDecision",
                }
            ),
            "PostToolUse": frozenset({"suppressOutput"}),
        },
        # event_map: identity (Codex shares Claude's event names)
        autorun_to_harness_cli_events={
            "PreToolUse": "PreToolUse",
            "PostToolUse": "PostToolUse",
            "UserPromptSubmit": "UserPromptSubmit",
            "Stop": "Stop",
            "SessionStart": "SessionStart",
            "SessionEnd": "SessionEnd",
            # https://learn.chatgpt.com/docs/hooks (PermissionRequest)
            "PermissionRequest": "PermissionRequest",
            # https://developers.openai.com/codex/hooks: block re-runs the subagent.
            "SubagentStop": "SubagentStop",
            "PreCompact": "PreCompact",
            "PostCompact": "PostCompact",
        },
    )
)


PI = register(
    Platform(
        name="pi",
        windows_hook_shell="none",
        display_name="Pi",
        binary="pi",
        detect_env_vars=("PI_CODING_AGENT", "PI_SESSION_ID"),
        detect_session_keys=("PI_SESSION_ID",),
        standalone_session_env_vars=("PI_SESSION_ID",),
        detect_path_hints=(".pi/agent",),
        has_hooks=True,
        schema_type="strict",
        hook_protocol=PI_HOOKS,
        tool_names=_PI_TOOLS,
        task_management_style="task_tools",
        task_create_tools=frozenset({"TaskCreate"}),
        task_update_tools=frozenset({"TaskUpdate"}),
        task_review_tools=frozenset({"TaskList", "TaskGet"}),
        task_record_source="pi_task_tool",
        task_dependency_syntax="{task_update}({task_id_param}=N, addBlockedBy=[M])",
        native_task_statuses=frozenset(
            {"pending", "in_progress", "completed", "deleted"}
        ),
        # session_start reason "fork" (Pi 1.0.4 dist/core/extensions/types.d.ts).
        fork_session_start_sources=("fork",),
        # The extension's input-time frame names ctx.mode ("tui" | "rpc" |
        # "json" | "print", Pi 1.9.0 core/extensions/types.ts ExtensionMode).
        # Print mode's own prompts also arrive with source "interactive".
        human_prompt_entrypoints=frozenset({"tui"}),
        config_dir="~/.pi/agent/",
        config_dir_env_vars=("PI_CODING_AGENT_DIR",),
        skill_search_routes=(ConfigDirSkills("skills"),),
        memory_filename="AGENTS.md",
        memory_template="pi_template/AGENTS.md",
        memory_sentinel_slug="pi-agents-md",
        loads_shared_agents_skills=True,
        # Autorun stages a Pi package at packages/ar containing both the
        # extension and skills; additional selected plugins use sibling
        # package directories through the same installer step.
        native_skills=ConfigPackageSkills(),
        command_display_prefix="/ar ",
        command_invocation_hint="Type /ar <command>; the installed extension dispatches it directly.",
        skill_invocation_format="/skill:{name}",
        harness_cli_to_autorun_events={"tool_call": "PreToolUse"},
        supports_additional_context_events=frozenset(
            {"SessionStart", "UserPromptSubmit", "PostToolUse"}
        ),
        autorun_to_harness_cli_events={
            "PreToolUse": "PreToolUse",
            "PostToolUse": "PostToolUse",
            "UserPromptSubmit": "UserPromptSubmit",
            "Stop": "Stop",
            "SubagentStop": "agent_settled",
            "SessionStart": "SessionStart",
            "SessionEnd": "SessionEnd",
            "PreCompact": "PreCompact",
            "PostCompact": "PostCompact",
        },
        native_hook_events=frozenset(
            {
                "session_start",
                "before_agent_start",
                "tool_call",
                "tool_result",
                "session_before_compact",
                "session_compact",
                "session_tree",
                "agent_start",
                "agent_settled",
                "session_shutdown",
            }
        ),
        installed_hook_events=frozenset(
            {
                "SessionStart",
                "UserPromptSubmit",
                "PreToolUse",
                "PostToolUse",
                "PreCompact",
                "PostCompact",
                "Stop",
                "SubagentStop",
                "SessionEnd",
            }
        ),
    )
)


# Prime's wire contract is Pi's; ``replace`` (not a fresh HookProtocol) so any
# future non-default PI_HOOKS field reaches Prime the way every other PI field
# does through ``PRIME = replace(PI, ...)`` below.
PRIME_HOOKS = replace(PI_HOOKS, name="prime")

# Prime Agent is PrimeIntellect's build of the Pi coding agent: the shipped
# 0.7.1 bundle keeps Pi's runtime (its launcher's helper is named
# __piBundleCreateRequire and it sets PI_CODING_AGENT=true in subprocesses)
# and rebrands the config dir via pkg.piConfig = {name: "prime-agent",
# configDir: ".prime/agent"}. Everything except identity, discovery paths,
# and the wire label is therefore inherited from PI verbatim: same template,
# same extension step, same event and tool contracts.
PRIME = register(
    replace(
        PI,
        name="prime",
        display_name="Prime Agent",
        binary="prime-agent",
        # Prime sets PI_CODING_AGENT (Pi's spelling) even in its own build,
        # so no environment signal distinguishes the two. Prime claims none:
        # the installed extension always passes cliType explicitly, and
        # transcript paths carry .prime/agent for the path-hint route. Its
        # env prefix is PRIME_AGENT (from piConfig.name), which names the
        # config-dir override below.
        detect_env_vars=(),
        detect_session_keys=(),
        standalone_session_env_vars=(),
        detect_path_hints=(".prime/agent",),
        config_dir="~/.prime/agent/",
        config_dir_env_vars=("PRIME_AGENT_CODING_AGENT_DIR",),
        hook_protocol=PRIME_HOOKS,
        task_record_source="prime_task_tool",
        memory_sentinel_slug="prime-agents-md",
        runtime_version_max_exclusive=(0, 10, 0),
        runtime_variants=(
            RuntimeVariant(
                minimum_inclusive=(0, 10, 0),
                overrides={
                    "install_flavor": "prime-rust",
                    "has_hooks": False,
                    "schema_type": "none",
                    "hook_protocol": NO_HOOKS,
                    "native_hook_events": frozenset(),
                    "installed_hook_events": frozenset(),
                    "supports_additional_context_events": frozenset(),
                    "runtime_version_max_exclusive": (),
                    "native_skills": ConfigDirSkills("skills"),
                    "memory_template": "prime_rust_template/AGENTS.md",
                },
                install_notice=(
                    "Prime Agent {version} has no external enforcement hook; "
                    "installing its AGENTS.md guidance and skill surfaces."
                ),
            ),
        ),
    )
)


FORGECODE = register(
    Platform(
        name="forgecode",
        display_name="ForgeCode",
        binary="forge",
        detect_env_vars=("FORGE_CONFIG", "_FORGE_CONVERSATION_ID"),
        standalone_session_env_vars=("_FORGE_CONVERSATION_ID",),
        detect_path_hints=(".forge",),
        has_hooks=False,
        schema_type="none",  # no hook responses
        hook_protocol=NO_HOOKS,
        config_dir="~/.forge/",
        config_dir_env_vars=("FORGE_CONFIG",),
        # ForgeCode's own rule: FORGE_CONFIG, else ~/forge when it exists,
        # else ~/.forge (`forge cmd list`, 2.13.21, with files in both).
        config_dirs_preferred_when_present=("~/forge/",),
        retired_config_dirs=("~/.forge/",),
        template_dir="forgecode_template",
        # Skills follow the same base as commands and AGENTS.md (`forge list
        # skill`, 2.13.21: only <base>/skills is listed). A fixed ~/forge/skills
        # created ~/forge on a machine with only ~/.forge, which by the rule
        # above moved ForgeCode's base away from the user's configuration.
        skill_search_routes=(ConfigDirSkills("skills"),),
        memory_filename="AGENTS.md",
        memory_template="forgecode_template/AGENTS.md",
        memory_sentinel_slug="forgecode-agents-md",
        # Commands arrive as files whose name IS the invocation, and ':' is
        # illegal in ForgeCode command filenames, so the shipped documents are
        # ar-<cmd>.md. Guidance must teach the spelling those files create.
        command_display_prefix="/ar-",
        command_invocation_hint=(
            "Type /ar:<command>. ForgeCode delivers no events to autorun, so "
            "only the installed command files run and guards stay advisory."
        ),
        # ForgeCode exposes skills through a model-facing `skill` tool, with no
        # user-typed invocation of its own.
        skill_invocation_format="the {name} skill",
        # https://forgecode.dev/docs/skills/ documents ~/.agents/skills as the
        # "agents" tier between project (.forge/skills) and global, and
        # forge_domain's Env::agents_skills_path() resolves it as
        # home.join(".agents/skills") (string present in the shipped binary).
        # ForgeCode has no package mechanism, so its documented harness-owned
        # global root is the native publication route.
        loads_shared_agents_skills=True,
        native_skills=ConfigDirSkills("skills"),
        # tool_names empty: not relevant without hooks (advisory AGENTS.md only)
    )
)


OPENCODE = register(
    Platform(
        name="opencode",
        windows_hook_shell="none",
        display_name="OpenCode",
        binary="opencode",
        # OPENCODE_CONFIG / OPENCODE_CONFIG_DIR are worth detecting because a
        # user who set them is running OpenCode, but neither relocates the
        # config dir — see config_dir_env_vars below. No session env var is
        # documented, so standalone identity needs --session or
        # AUTORUN_SESSION_ID like the Claude fallback.
        detect_env_vars=("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR"),
        detect_path_hints=(".opencode", ".config/opencode"),
        # Enforced through the installed JS plugin: `tool.execute.before`
        # carries every tool call to the daemon socket and throws on deny, in
        # the role external hook commands play elsewhere. autorun ships one
        # plugin file for this harness only: OpenCode runs on Bun and loads it
        # in-process, so its users already have that runtime. No other
        # platform may pull in a second runtime — Python is the only one
        # autorun requires everywhere else.
        has_hooks=True,
        schema_type="strict",
        hook_protocol=OPENCODE_HOOKS,
        tool_names=_OPENCODE_TOOLS,
        config_dir="~/.config/opencode/",
        # Probed against opencode 1.18.13: with OPENCODE_CONFIG_DIR pointed at
        # an empty directory, `opencode serve` still loaded
        # ~/.config/opencode/opencode.json; with XDG_CONFIG_HOME set it loaded
        # <XDG>/opencode/opencode.json. XDG_CONFIG_HOME names the parent, so
        # the harness subdirectory is appended.
        config_dir_env_vars=("XDG_CONFIG_HOME",),
        config_dir_env_var_subdir="opencode",
        skill_search_routes=(
            ConfigDirSkills("skills"),
            HomeDirSkills(".claude/skills"),
        ),
        memory_filename="AGENTS.md",
        memory_template="opencode_template/AGENTS.md",
        memory_sentinel_slug="opencode-agents-md",
        # OpenCode also reads ~/.agents/skills, but distributed autorun skills
        # default to OpenCode's own global root instead of claiming the user's
        # cross-client authoring namespace.
        loads_shared_agents_skills=True,
        native_skills=ConfigDirSkills("skills"),
        # Commands are Claude-format markdown ($ARGUMENTS, $1..$N, !`cmd`,
        # @path) copied from the portable bundle; the files are named
        # ar-<cmd>.md, so typed invocation stays /ar-<cmd>, and every other
        # control command reaches the daemon through the plugin's registered
        # `autorun` tool.
        command_display_prefix="/ar-",
        command_invocation_hint=(
            "Type /ar:<command> for the installed files; every other control "
            "command reaches autorun through the `autorun` tool. Blocked "
            "tools are vetoed in-process by the autorun plugin."
        ),
        # OpenCode also reaches skills through its native `skill` tool.
        skill_invocation_format="the {name} skill",
        task_management_style="bulk_todos",
        task_bulk_tools=frozenset({"todowrite"}),
        task_review_tools=frozenset({"todoread"}),
        task_record_source="opencode_todo",
        native_task_statuses=frozenset({"pending", "in_progress", "completed", "deleted"}),
        supports_additional_context_events=frozenset({"UserPromptSubmit", "PostToolUse"}),
        native_hook_events=frozenset({
            "chat.message",
            "tool.execute.before",
            "event:todo.updated",
            "event:session.idle",
            "experimental.session.compacting",
            "event:session.compacted",
        }),
        installed_hook_events=frozenset({
            "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "PreCompact", "PostCompact"
        }),
        autorun_to_harness_cli_events={
            "UserPromptSubmit": "chat.message",
            "PreToolUse": "tool.execute.before",
            "PostToolUse": "event:todo.updated",
            "Stop": "event:session.idle",
            "PreCompact": "experimental.session.compacting",
            "PostCompact": "event:session.compacted",
        },
        harness_cli_to_autorun_events={"tool.execute.before": "PreToolUse"},
    )
)


# === Lookup API ============================================================


@dataclass(frozen=True, slots=True)
class StandaloneSessionIdentity:
    """One explicit or unambiguous logical-session identity."""

    session_id: str
    source: str
    platform_name: str | None = None


class SessionIdentityResolutionError(ValueError):
    """Standalone CLI session selection was missing or ambiguous."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _session_environment_keys() -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            key
            for platform in PLATFORMS.values()
            for key in platform.standalone_session_env_vars
        )
    )


def standalone_session_help() -> str:
    """Describe standalone session selection from registry metadata."""
    keys = ", ".join(f"${key}" for key in _session_environment_keys())
    return (
        "Session ID (default precedence: --session, $AUTORUN_SESSION_ID, "
        f"then one unambiguous active-harness value from {keys})"
    )


def resolve_standalone_session_identity(
    explicit_session_id: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> StandaloneSessionIdentity:
    """Resolve a standalone command's logical session without harness bias."""
    environment = os.environ if environ is None else environ
    explicit_value = (
        explicit_session_id.strip()
        if isinstance(explicit_session_id, str)
        else ""
    )
    if explicit_value:
        return StandaloneSessionIdentity(
            session_id=explicit_value,
            source="--session",
        )

    shared = environment.get("AUTORUN_SESSION_ID", "").strip()
    if shared:
        return StandaloneSessionIdentity(
            session_id=shared,
            source="AUTORUN_SESSION_ID",
        )

    candidates: dict[str, list[tuple[str, str]]] = {}
    for platform in PLATFORMS.values():
        values = [
            (key, environment.get(key, "").strip())
            for key in platform.standalone_session_env_vars
            if environment.get(key, "").strip()
        ]
        if values:
            candidates[platform.name] = values

    selected_name = environment.get("AUTORUN_CLI_TYPE", "").strip().lower()
    selected_name = CUSTOM_HARNESS_FLAVOR_ALIASES.get(
        selected_name,
        selected_name,
    )
    if selected_name:
        selected = PLATFORMS.get(selected_name)
        if selected is None:
            known = ", ".join(PLATFORMS)
            raise SessionIdentityResolutionError(
                f"Unknown AUTORUN_CLI_TYPE {selected_name!r}; expected one of "
                f"{known}, or pass --session SESSION_ID.",
                reason="invalid-harness",
            )
        selected_values = candidates.get(selected.name, [])
        unique = {value for _key, value in selected_values}
        if len(unique) == 1:
            key = selected_values[0][0]
            return StandaloneSessionIdentity(
                session_id=next(iter(unique)),
                source=key,
                platform_name=selected.name,
            )
        expected = ", ".join(selected.standalone_session_env_vars)
        if not selected_values:
            raise SessionIdentityResolutionError(
                f"AUTORUN_CLI_TYPE selects {selected.display_name}, but none "
                f"of {expected} is set; pass --session SESSION_ID.",
                reason="missing",
            )
        keys = ", ".join(key for key, _value in selected_values)
        raise SessionIdentityResolutionError(
            f"Conflicting {selected.display_name} session identities in "
            f"{keys}; pass --session SESSION_ID.",
            reason="ambiguous",
        )

    flattened = [
        (platform_name, key, value)
        for platform_name, values in candidates.items()
        for key, value in values
    ]
    unique = {value for _platform, _key, value in flattened}
    if len(unique) == 1:
        platforms = {platform for platform, _key, _value in flattened}
        source = (
            flattened[0][1]
            if len(flattened) == 1
            else "unambiguous harness environment"
        )
        return StandaloneSessionIdentity(
            session_id=next(iter(unique)),
            source=source,
            platform_name=(
                next(iter(platforms))
                if len(platforms) == 1
                else None
            ),
        )
    if not flattened:
        raise SessionIdentityResolutionError(
            "No standalone session identity found; pass --session SESSION_ID, "
            "set AUTORUN_SESSION_ID, or run inside a supported harness that "
            f"exports one of {', '.join(_session_environment_keys())}.",
            reason="missing",
        )

    keys = ", ".join(key for _platform, key, _value in flattened)
    raise SessionIdentityResolutionError(
        f"Ambiguous standalone session identities are set in {keys}; pass "
        "--session SESSION_ID or set AUTORUN_CLI_TYPE to the active harness.",
        reason="ambiguous",
    )


def get_platform(name: str) -> Platform | None:
    """Return Platform by name, or None if not registered."""
    return PLATFORMS.get(name)


def hook_platforms() -> list[Platform]:
    """All platforms that support external hooks (excludes ForgeCode)."""
    return [p for p in PLATFORMS.values() if p.has_hooks]


#: A variable naming a project directory (GEMINI_PROJECT_DIR, CODEX_PROJECT_DIR)
#: identifies a harness only when Claude's is absent: Gemini CLI sets
#: CLAUDE_PROJECT_DIR as a compatibility alias of its own
#: (https://geminicli.com/docs/hooks/), and a child process inherits them, so
#: beside it they tell harnesses apart no better than the cwd. Session ids do.
PROJECT_DIR_ENV_SUFFIX = "_PROJECT_DIR"
CLAUDE_PROJECT_DIR_ENV = "CLAUDE_PROJECT_DIR"


def env_var_identifies_harness(name: str, environ) -> bool:
    """Whether a set detection variable counts toward naming its harness."""
    if not environ.get(name):
        return False
    return not (name.endswith(PROJECT_DIR_ENV_SUFFIX) and environ.get(CLAUDE_PROJECT_DIR_ENV))


def detection_platforms() -> list[Platform]:
    """All non-default platforms in detection priority order.

    Claude is the fallback default so it's excluded from positive detection.
    """
    priority = {"antigravity": -10}
    return sorted(
        (p for p in PLATFORMS.values() if p.name != "claude"),
        key=lambda p: priority.get(p.name, 0),
    )


def platform_for(name: str | None) -> Platform:
    """Return a known Platform, defaulting to Claude for unknown legacy callers."""
    return PLATFORMS.get(name or "", PLATFORMS["claude"])


def to_autorun_event(event: str, harness_name: str | None) -> str:
    """Map a harness CLI event to the autorun name consumed by ``@app.on``."""
    platform = platform_for(harness_name)
    return platform.harness_cli_to_autorun_events.get(event, event)


def to_harness_cli_event(event: str, harness_name: str | None) -> str:
    """Map an autorun dispatcher event to the harness CLI's native name."""
    platform = platform_for(harness_name)
    return platform.autorun_to_harness_cli_events.get(event, event)


def writes_whole_task_list(cli_type: str | None) -> bool:
    """Whether this harness's task tool rewrites the whole list at once.

    update_plan, write_todos, todo_write and todowrite each take the full list,
    and an item left out is removed, so guidance for them names that one tool
    and never a per-task call (``tool(id="X", status=...)``) or a list tool.
    """
    return platform_for(cli_type).task_management_style in ("plan_checklist", "bulk_todos")


def task_tool_role(cli_type: str | None, tool_name: str | None) -> str | None:
    """Classify a tool according to the platform's native task surface.

    Return values are deliberately small strings so hot-path hook code can
    dispatch without importing platform-specific classes or branching on CLI
    names: "create", "update", "review", "bulk", "plan", or None.
    """
    if not tool_name:
        return None

    def role_for(platform: Platform) -> str | None:
        if tool_name in platform.task_plan_tools:
            return "plan"
        if tool_name in platform.task_bulk_tools:
            return "bulk"
        if tool_name in platform.task_create_tools:
            return "create"
        if tool_name in platform.task_update_tools:
            return "update"
        if tool_name in platform.task_review_tools:
            return "review"
        return None

    platform = get_platform(cli_type or "")
    if platform is not None:
        return role_for(platform)

    # Backward compatibility and daemon robustness: older tests/hooks may omit
    # cli_type. Infer by native tool name only when no known platform was given.
    for candidate in PLATFORMS.values():
        role = role_for(candidate)
        if role is not None:
            return role
    return None


def is_task_tool(cli_type: str | None, tool_name: str | None) -> bool:
    """True when tool_name is any native task/checklist tool for cli_type."""
    return task_tool_role(cli_type, tool_name) is not None


def is_task_progress_tool(cli_type: str | None, tool_name: str | None) -> bool:
    """True when tool_name can create/update task state for cli_type."""
    return task_tool_role(cli_type, tool_name) in {"create", "update", "bulk", "plan"}


TASK_CREATE_CAPABILITY_ROLES = frozenset({"create", "bulk", "plan"})
TASK_UPDATE_CAPABILITY_ROLES = frozenset({"update", "bulk", "plan"})
TASK_PROGRESS_CAPABILITY_ROLES = (
    TASK_CREATE_CAPABILITY_ROLES | TASK_UPDATE_CAPABILITY_ROLES
)


def task_capability_is_known(active_tools: frozenset[str] | None) -> bool:
    """Whether a session's task-tool capability is known.

    ``active_tools`` comes from one of two places. The Pi-family bridge reports
    the session's whole tool list (``pi.getActiveTools()``). For a harness that
    reports nothing, a main session whose own task-tool switch is on gets the
    harness's registered task tools (:func:`task_tools_proven_by_switch`): a set
    that is complete for task roles and says nothing about any other tool, so
    ask it task questions only. Everything else, including a payload that fails
    ``normalize_hook_payload``'s shape check, arrives as ``None``: unknown, and
    the two spellings of that live here once rather than at each caller. A
    known-empty ``frozenset()`` is an answer, not a missing one.
    """
    return isinstance(active_tools, frozenset)


def task_progress_capability_available(
    cli_type: str | None,
    active_tools: frozenset[str] | None,
    required_roles: frozenset[str] = TASK_PROGRESS_CAPABILITY_ROLES,
) -> bool:
    """Whether this request can perform a required task mutation.

    ``active_tools`` is the strongest evidence when an in-process bridge can
    report it. Codex ``permission_mode`` is deliberately absent from this
    contract because current Codex derives it from approval policy, not
    collaboration mode. Current Codex command hooks expose neither
    collaboration mode nor an effective tool list;
    :func:`task_enforcement_capability_available` applies that platform's
    positive-evidence rule to task-only gates. This lower-level availability
    check preserves legacy unknown behavior, and an explicit empty set remains
    known-empty.
    """
    if not task_capability_is_known(active_tools):
        return True
    return any(
        task_tool_role(cli_type, tool_name) in required_roles
        for tool_name in active_tools
    )


def task_enforcement_capability_available(
    cli_type: str | None,
    active_tools: frozenset[str] | None,
    required_roles: frozenset[str] = TASK_PROGRESS_CAPABILITY_ROLES,
) -> bool:
    """Whether task-only reminders or gates have enough capability evidence."""
    platform = platform_for(cli_type)
    if (
        not task_capability_is_known(active_tools)
        and platform.task_enforcement_requires_tool_evidence
    ):
        return False
    return task_progress_capability_available(
        cli_type,
        active_tools,
        required_roles,
    )


_SWITCH_ON = frozenset({"1", "true", "yes", "on"})
_SWITCH_OFF = frozenset({"0", "false", "no", "off"})


def task_tools_proven_by_switch(
    cli_type: str | None, harness_env: "Mapping[str, str] | None"
) -> frozenset[str] | None:
    """The task tools a harness's own switch proves present, or None.

    ``harness_env`` holds the switch variables the hook process forwarded
    (see :class:`TaskToolSwitch`). None means unproven, never absent: without
    the switch a Claude session on an older model still has its tools, so the
    caller keeps treating capability as unknown.
    """
    switch = platform_for(cli_type).task_tool_switch
    if switch is None or not switch.env or not isinstance(harness_env, Mapping):
        return None
    if str(harness_env.get(switch.env, "")).strip().lower() not in _SWITCH_ON:
        return None
    if any(
        str(harness_env.get(name, "")).strip().lower() in _SWITCH_OFF
        for name in switch.env_off
    ):
        return None
    return registered_task_tools(cli_type)


def registered_task_tools(cli_type: str | None) -> frozenset[str]:
    """Every task tool name this registry lists for one harness, in any role."""
    platform = platform_for(cli_type)
    return (
        platform.task_create_tools
        | platform.task_update_tools
        | platform.task_review_tools
        | platform.task_bulk_tools
        | platform.task_plan_tools
    )


def task_tool_switch_env_names() -> frozenset[str]:
    """Every variable a hook process must forward for some harness's switch."""
    return frozenset(
        name
        for platform in PLATFORMS.values()
        if platform.task_tool_switch is not None
        for name in platform.task_tool_switch.forwarded_env()
    )


def host_task_list_env_names() -> frozenset[str]:
    """Every variable a hook process must forward to recognise a host task list."""
    return frozenset(
        name
        for platform in PLATFORMS.values()
        for host in platform.host_task_lists
        for name in host.forwarded_env()
    )


def forwarded_harness_env_names() -> frozenset[str]:
    """Every harness variable a hook process copies into ``autorun_harness_env``.

    The daemon does not share the session's environment. Both hook paths copy
    these: ``hooks/hook_entry.py`` (its own pinned tuple, since it imports no
    autorun module) and ``client.prepare_payload_for_daemon`` (the
    ``autorun --cli <harness>`` console command).
    """
    return task_tool_switch_env_names() | host_task_list_env_names()


def forwarded_harness_entrypoint(
    platform: Platform, harness_env: "Mapping[str, str] | None"
) -> str | None:
    """Read the host's entrypoint marker without requiring its task-list tool."""
    if isinstance(harness_env, Mapping):
        for host in platform.host_task_lists:
            value = harness_env.get(host.entrypoint_env)
            if isinstance(value, str) and value:
                return value
    return None


def host_task_list_tool(
    cli_type: str | None, harness_env: "Mapping[str, str] | None"
) -> str | None:
    """The task-list tool a host application gives this session, or None.

    ``harness_env`` is what the hook process forwarded. None means the session
    has no such host, and autorun's ordinary task guidance applies.
    """
    if not isinstance(harness_env, Mapping):
        return None
    for host in platform_for(cli_type).host_task_lists:
        if host.matches(harness_env):
            return host.tool
    return None


def agent_spawn_tools_for(cli_type: "str | None") -> frozenset[str]:
    """Return the spawn-tool names to trust for one harness.

    Mirrors :func:`task_tool_role`: a known harness answers only for its own
    names, so a payload naming another harness's spawn tool cannot seed this
    one's ledger. An unknown or custom harness falls back to every declared
    name, because recording a real spawn matters more than excluding a
    hypothetical forgery from a harness nobody has registered.
    """
    platform = get_platform(cli_type or "")
    if platform is not None and platform.agent_spawn_tools:
        return platform.agent_spawn_tools
    if platform is not None:
        return frozenset()
    return frozenset().union(*(p.agent_spawn_tools for p in PLATFORMS.values()))


# Shared guard guidance; importing it must not load the daemon.
CANONICAL_COMMAND_PREFIX = "/ar:"
CLI_TOOL_NAMES: dict[str, dict[str, str]] = {name: dict(p.tool_names) for name, p in PLATFORMS.items() if p.tool_names}

def get_tool_names(cli_type: str) -> dict[str, str]:
    """Get tool name dict for a CLI. Returns empty dict for unknown CLIs.

    Unknown CLI → all placeholders pass through unchanged (safe, generic).
    """
    return CLI_TOOL_NAMES.get(cli_type, {})


def command_display_prefix(cli_type: str | None) -> str:
    """Return the preferred user-facing autorun command prefix for a platform."""
    return platform_for(cli_type).command_display_prefix or CANONICAL_COMMAND_PREFIX


def format_command_for_cli(command: str, cli_type: str | None) -> str:
    """Render one canonical /ar:* command in the platform's preferred spelling."""
    display_prefix = command_display_prefix(cli_type)
    if display_prefix == CANONICAL_COMMAND_PREFIX:
        return command
    if command.startswith(CANONICAL_COMMAND_PREFIX):
        return f"{display_prefix}{command[len(CANONICAL_COMMAND_PREFIX) :]}"
    return command


def format_commands_for_cli(text: str, cli_type: str | None) -> str:
    """Render canonical /ar:* command mentions for the target platform."""
    display_prefix = command_display_prefix(cli_type)
    if display_prefix == CANONICAL_COMMAND_PREFIX:
        return text
    return text.replace(CANONICAL_COMMAND_PREFIX, display_prefix)


@lru_cache(maxsize=64)
def format_suggestion(msg: str, cli_type: str) -> str:
    """Resolve {tool_key} placeholders in safety-guard suggestion strings to the
    correct CLI-specific guidance, so the AI receives actionable instructions.

    WHY THIS EXISTS:
        Safety guards block bash commands (grep, find, cat, etc.) and suggest the
        equivalent AI tool or shell affordance instead. Without this, Claude
        would be told "use Grep" while Gemini (which calls it grep_search) or
        Codex (which should use rg/apply_patch/update_plan) would receive wrong
        instructions. The daemon handles multiple CLIs on the same socket, so
        cli_type determines which guidance to use per request.

    WHY lru_cache:
        The daemon is shared across all concurrent AI sessions (multiple Claude and
        Gemini instances). AIs retry blocked commands, and multiple sessions trigger
        the same integrations independently. Input space is bounded: ~14 integrations
        × 2 CLIs + 2 policy_blocked × 2 CLIs ≈ 32 unique (msg, cli_type) pairs.
        maxsize=64 comfortably covers this with room for growth.

    WHY str.replace() NOT str.format_map():
        format_map() raises ValueError on positional fields like `xargs -I{} mv {}`,
        which appear in shell examples in the git clean suggestion string. str.replace()
        is safe for arbitrary text and only substitutes exact dispatch table keys.

    Only replaces {grep}, {glob}, {read}, {write}, {edit}, {bash}, {ls}.
    Everything else — {args}, {}, {0}, shell syntax — passes through unchanged.

    Args:
        msg: Suggestion string with optional {tool_key} placeholders.
        cli_type: CLI identifier ("claude", "gemini", or any future CLI).

    Returns:
        msg with guidance placeholders resolved for cli_type. Unknown CLI or unknown
        placeholder leaves msg unchanged.
    """
    for key, value in get_tool_names(cli_type).items():
        msg = msg.replace(f"{{{key}}}", value)
    return format_commands_for_cli(msg, cli_type)
