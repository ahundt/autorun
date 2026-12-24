#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Copyright 2025 Andrew Hundt <ATHundt@gmail.com>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
Autorun v0.7 Core - Click/Typer-style Decorator Framework

Provides:
- LazyTranscript: Deferred string conversion for performance
- ThreadSafeDB: In-memory cache layer for daemon performance
- EventContext: Rich context with magic __getattr__/__setattr__ state access
- AutorunApp: Click-style decorator registration
- AutorunDaemon: AsyncIO Unix socket server

Reuses session_manager.py entirely (421 lines of battle-tested RAII code).
"""

import os
import re
import functools
import json
import asyncio
import signal
import subprocess
import time
import copy
import threading
import contextlib
import hashlib
import math
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Dict, List, Callable, Set, Union, Literal
from functools import lru_cache

from collections import OrderedDict

# Reuse existing session_manager (CRITICAL: preserves RAII, locks, backends)
from .session_manager import (
    SessionBackendError,
    SessionPersistenceError,
    SessionStateError,
    SessionTimeoutError,
    session_state,
    # Re-exported: callers reach these as core.<name>, and tests patch them
    # there, but each rule belongs beside the lock and exceptions it reads.
    HOOK_STATE_LOCK_TIMEOUT,
    STATE_LOCK_MAX_WAIT_SECONDS,  # noqa: F401 - compatibility export used by tests/callers
    STATE_LOCK_RESPONSE_RESERVE_SECONDS,  # noqa: F401 - compatibility export
    state_failure_is_contention,
    state_lock_timeout,
)
from .config import CONFIG, HOOK_DEADLINE_PAYLOAD_KEY, monotonic_deadline
from .platforms import (
    PLATFORMS as _PLATFORMS,
    hook_platforms,
    platform_for,
    to_autorun_event,
    to_harness_cli_event,
)
from . import ipc
from .disk_reserve import arm as disk_reserve_arm
from .logging_utils import get_logger

# === CONFIGURATION ===
ipc.ensure_config_dir()
LOCK_PATH = ipc.AUTORUN_LOCK_PATH

# Backward-compatible private aliases for callers/tests from the original
# record-format change. IPC owns the daemon record contract.
PROCESS_BIRTH_UNITS_PER_SECOND = ipc.PROCESS_BIRTH_UNITS_PER_SECOND
_process_start_units = ipc.process_start_units


IDLE_TIMEOUT = 1800  # 30 minutes

# Advisory in-memory state has no durable home, so nothing else would ever
# remove it. A daemon can serve thousands of sessions over days, and every
# counter left behind is held until it exits. These bounds are what stops
# that; they are limits, not a tuning target, so the numbers are chosen to be
# comfortably larger than any live working set.
VOLATILE_MAX_ENTRIES = int(CONFIG.get("volatile_state_max_entries", 4096))
VOLATILE_MAX_BYTES = int(CONFIG.get("volatile_state_max_bytes", 8 * 1024 * 1024))
VOLATILE_MAX_AGE_SECONDS = float(CONFIG.get("volatile_state_max_age_seconds", 86400.0))
_DISPATCH_TIMEOUT_BY_EVENT = dict(CONFIG.get("daemon_dispatch_timeouts_seconds", {}))


def dispatch_timeout_for_event(event: str) -> float:
    """Return the daemon handler budget for a hook event."""
    return _DISPATCH_TIMEOUT_BY_EVENT.get(event, 2.0)


# Shared transport bound; keep this export for existing callers.
from .ipc import READ_BUFFER_LIMIT

# === LOGGING ===
# Keep package import side-effect-light. Metadata commands such as
# `autorun --version` import this module indirectly and must not require write
# access to ~/.autorun/daemon.log. Daemon entry points opt into file logging.
logger = get_logger("autorun")


class StateWriteStatus(str, Enum):
    """What the persistence layer has established about a state write."""

    DURABLE = "durable"
    STAGED = "staged"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class StateWriteOutcome:
    """Typed result for non-raising hook state writes."""

    status: StateWriteStatus
    error: "SessionStateError | None" = None

    @property
    def accepted(self) -> bool:
        return self.status is not StateWriteStatus.FAILED


from .platforms import CANONICAL_COMMAND_PREFIX


_COMMAND_STARTS_AGENT_TURN_ATTRIBUTE = "__autorun_starts_agent_turn__"


def command_starts_agent_turn(handler: Callable) -> bool:
    """Return the turn behavior declared by ``AutorunApp.command``."""
    return getattr(handler, _COMMAND_STARTS_AGENT_TURN_ATTRIBUTE, False) is True


@dataclass(frozen=True)
class CommandMatch:
    handler: Callable
    alias: str
    activation_prompt: str
    starts_agent_turn: bool = False
    arguments: str = ""


def apply_command_match(ctx, match: "CommandMatch") -> None:
    """Put everything a matched command's handler reads onto ``ctx``.

    Command handlers do not receive the match; they read it off the context,
    so this is what stands between "the matcher found it" and "the handler can
    see it". Keeping it in one function means a handler and a test that
    prepares a context for that handler cannot end up disagreeing about which
    fields exist — which is how ``command_arguments`` came to be populated on
    the dispatch path and nowhere else.
    """
    ctx.activation_prompt = match.activation_prompt
    object.__setattr__(ctx, "_command_arguments", match.arguments)


# === CLI TOOL GUIDANCE DISPATCH TABLE ===
# Maps CLI type → {template_key: model-facing guidance} for suggestion strings.
# Template keys ({read}, {edit}, etc.) are used in DEFAULT_INTEGRATIONS suggestion
# strings, parallel to the {args} substitution in Integration.redirect (plugins.py:531).
# Adding a new CLI: add one entry here. No other changes required.
#
# THREE GUIDANCE LAYERS:
#
#   1. API tool_name  — what the AI uses in its tool call (hooks key off this)
#                       Claude Code: PascalCase  e.g. "Glob", "Grep", "Read"
#                       Gemini CLI:  snake_case  e.g. "glob", "grep_search", "read_file"
#                       Codex CLI:   shell/apply_patch/update_plan where no
#                                    Claude-style search/read/write tool exists
#                       Confirmed by hook matchers:
#                         hooks/hooks.json                        PreToolUse  "Write|Edit|Bash|ExitPlanMode"
#                         src/autorun/gemini_template/hooks/hooks.json
#                                                                 BeforeTool  "write_file|run_shell_command|replace|read_file|glob|grep_search"
#
#   2. CLI display name — what the user sees rendered in the terminal (cosmetic only)
#                         Claude Code renders "Glob" as "Search" in terminal output.
#                         Gemini CLI matches display name to API name.
#                         This is a UI rendering choice; hooks and AI calls use API names.
#
#   3. Bash command     — the shell command being BLOCKED in DEFAULT_INTEGRATIONS
#                         e.g. blocking "sed -i" (bash) and suggesting {edit} (AI tool)
#                         These are different namespaces — "sed" bash ≠ "Edit" AI tool.
#
# The values in this table are model-facing strings. For Claude/Gemini they are
# API tool_names (layer 1), NOT CLI display names (layer 2). For Codex they may
# name shell commands such as `rg --files` when Codex has no dedicated model tool.
# The UX mismatch (Claude "Glob" displayed as "Search") is cosmetic, not functional.
from .platforms import (CLI_TOOL_NAMES, get_tool_names, command_display_prefix,
                        format_command_for_cli, format_commands_for_cli, format_suggestion)


def _command_prefixes_for_cli(cli_type: str | None) -> tuple[str, ...]:
    """Return accepted autorun command prefixes for a platform.

    Unknown callers get the union of hook-platform prefixes so tests and older
    hook payloads can still normalize prompt text before cli_type is known.
    """
    if cli_type:
        return platform_for(cli_type).command_prefixes

    prefixes: list[str] = [CANONICAL_COMMAND_PREFIX]
    for platform in hook_platforms():
        prefixes.extend(platform.command_prefixes)
    return tuple(dict.fromkeys(prefixes))


# Command names that once dispatched and are no longer advertised anywhere: no
# command document, no harness catalog entry, no registered alias. Mapping them
# here is input tolerance only, so a user who remembers a spelling autorun used
# to document still gets the command they meant. Never add a name that never
# dispatched — an undocumented spelling that silently works is a second surface
# to maintain.
_RETIRED_COMMAND_SPELLINGS = {
    "task-status": "task status",
    "task-ignore": "task ignore",
    # Names autorun advertised before each command kept a single name.
    "st": "status",
    "afst": "status",
    "blocks": "status",
    "globalstatus": "status",
    "a": "file allow",
    "allow": "file allow",
    "afa": "file allow",
    "j": "file justify",
    "justify": "file justify",
    "afj": "file justify",
    "f": "file existing-only",
    "find": "file existing-only",
    "afs": "file existing-only",
    "run": "go",
    "autorun": "go",
    "gp": "goprocess",
    "proc": "goprocess",
    "autoproc": "goprocess",
    "x": "stop",
    "sos": "estop",
    "pn": "plannew",
    "pr": "planrefine",
    "pu": "planupdate",
    "pp": "planprocess",
    "pe": "planexport",
    "globalok": "ok --global",
    "globalno": "no --global",
    "globalclear": "clear --global",
}


def canonicalize_command_prompt(prompt: str, cli_type: str | None = None) -> str:
    """Normalize an accepted autorun prompt command to canonical /ar:* form."""
    prompt = prompt.strip()
    for prefix in sorted(_command_prefixes_for_cli(cli_type), key=len, reverse=True):
        if not prompt.startswith(prefix):
            continue
        suffix = prompt[len(prefix) :]
        if re.match(r"^[A-Za-z][A-Za-z0-9_-]*(?:\s|$)", suffix):
            name, separator, arguments = suffix.partition(" ")
            name = _RETIRED_COMMAND_SPELLINGS.get(name, name)
            return f"{CANONICAL_COMMAND_PREFIX}{name}{separator}{arguments}"
    return prompt


def user_only_refusal(command: str, cli_type: str | None) -> str:
    """What a guarded command answers anyone but the user, in this harness's spelling."""
    return CONFIG["user_only_command_refusal"].format(command=format_command_for_cli(command, cli_type))


AI_ECHO_CHANNEL = "ai-echo"
"""Channel for AI-targeted text the user has already been shown.

The Stop hook prints its denial, then re-delivers the same text to the AI on the
next PostToolUse because Claude Code drops additionalContext on Stop
(anthropics/claude-code#18534). The workaround below upgrades channel="ai" into
systemMessage so AI text actually arrives -- which would print that block to the
user a second time. This channel opts out of that upgrade only; delivery to the
AI is unchanged, on every Stop-block generation.

Suppression is by channel, never by comparing text. An AI repeating a mistake
produces an unchanged task list and therefore identical block text every time,
so skipping repeats would stop feeding it the override actions.
"""


# --- BUG #18534 WORKAROUND START --- DELETE THIS FUNCTION WHEN BUG IS FIXED ---
# https://github.com/anthropics/claude-code/issues/18534
# Claude Code PostToolUse additionalContext is documented but silently dropped.
# This upgrades the human_channels set so channel="ai" notifications also reach
# the user via systemMessage. Callers are unaffected — channel="ai" just works.
# TO REMOVE: Delete this function and replace its one call site in respond()
# PATHWAY 2 with:  human_channels = {"human", "both"}
def _bug_18534_human_channels(cli_type: str) -> set:
    """Return the set of channels that should merge into human_notifs.

    Normal (bug fixed or Gemini): {"human", "both"}
    Claude + bug active:          {"human", "both", "ai"}  — upgrades "ai" to also show in systemMessage

    Single key for both env var and CONFIG dict:
      AUTORUN_BUG_CLAUDE_CODE_IGNORES_ADDITIONAL_CONTEXT_JSON_ENTRY_BUG_18534_WORKAROUND_ENABLED

    Priority: env var > CONFIG dict (same pattern as AUTORUN_EXIT2_WORKAROUND).
    Env var values (case-insensitive):
      "true" / "1" / "auto" (default): workaround ON for Claude, OFF for Gemini
      "always": workaround ON for all CLIs (testing)
      "false" / "0" / "never": workaround OFF for all CLIs (bug fixed)
    CONFIG dict value: True/False (used when env var is unset).
    """
    from .config import workaround_applies
    from .platforms import get_platform

    _KEY = "AUTORUN_BUG_CLAUDE_CODE_IGNORES_ADDITIONAL_CONTEXT_JSON_ENTRY_BUG_18534_WORKAROUND_ENABLED"
    base = {"human", "both"}

    # The "ai" channel only needs to be folded into human channels for
    # platforms that DROP additionalContext (per Platform metadata). This
    # replaces hard-coded cli_type == "claude" checks with a registry query.
    platform = get_platform(cli_type)
    affected = bool(platform and platform.drops_additional_context)

    # REQUIREMENT: resolve through the shared grammar, never a local copy. This
    # site used to lowercase without stripping, so ` always ` worked for the
    # other two flags and silently did nothing here.
    if workaround_applies(_KEY, affected=affected):
        return base | {"ai"}
    return base


# --- BUG #18534 WORKAROUND END ---


def get_cli_event_name(autorun_event: str, cli_type: str) -> str:
    """Convert an autorun event name to a harness CLI response name.

    Args:
        autorun_event: Normalized autorun event name (e.g., "PreToolUse")
        cli_type: Target CLI identifier from autorun.platforms

    Returns:
        CLI-specific event name (e.g., "BeforeTool" for Gemini, "PreToolUse" for Claude)
    """
    return to_harness_cli_event(autorun_event, cli_type)


def task_tools_proven_by_settings(
    cli_type: str | None, cwd: str | None
) -> "frozenset[str] | None":
    """What a harness's own settings file says about its task tools.

    For a switch the hook process cannot see (no ``env``: Qwen Code's
    ``tools.todoWrite.enabled``), read the settings the harness reads: the
    workspace file, which overrides, then the user file under its config
    directory. The switch at its value proves the registered task tools; any
    other value proves them absent (an empty set, so task gates skip); a key
    set nowhere, or a file that will not parse even with its comments removed
    (the harness's own reading), leaves it unknown.
    """
    from .platforms import platform_for, registered_task_tools

    platform = platform_for(cli_type)
    switch = platform.task_tool_switch
    if switch is None or switch.env or not switch.proves_tools:
        return None
    from .installer.discovery import config_dir

    user_dir = config_dir(platform)
    candidates = []
    # The workspace directory is named like the default config directory
    # (`.qwen`), whatever QWEN_HOME relocates the user one to.
    workspace_name = Path(platform.config_dir).name if platform.config_dir else ""
    if cwd and workspace_name:
        candidates.append(Path(cwd) / workspace_name / switch.settings_file)
    if user_dir is not None:
        candidates.append(user_dir / switch.settings_file)
    for path in candidates:
        found = _settings_value(str(path), tuple(switch.settings_path))
        if found is _SETTINGS_UNREADABLE:
            return None
        if found is not _SETTINGS_ABSENT:
            return registered_task_tools(cli_type) if found == switch.value else frozenset()
    return None


_SETTINGS_ABSENT = object()
_SETTINGS_UNREADABLE = object()


def _settings_value(path: str, key: tuple) -> object:
    """One key from a JSON settings file, cached until the file changes."""
    try:
        status = os.stat(path)
    except OSError:
        return _SETTINGS_ABSENT
    return _settings_value_at(path, key, status.st_mtime_ns, status.st_size)


def _strip_json_comments(text: str) -> str:
    """``//`` and ``/* */`` comments removed, string literals untouched.

    Qwen Code and Gemini CLI read settings.json through strip-json-comments,
    so a commented file is valid to them; treating it as unreadable left a
    switch the user had set reported as unknown.
    """
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end == -1 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


@functools.lru_cache(maxsize=32)
def _settings_value_at(path: str, key: tuple, _mtime_ns: int, _size: int) -> object:
    try:
        node = json.loads(_strip_json_comments(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return _SETTINGS_UNREADABLE
    for part in key:
        if not isinstance(node, dict) or part not in node:
            return _SETTINGS_ABSENT
        node = node[part]
    return node


def normalize_hook_payload(payload: dict, truncate_transcript: bool = True) -> dict:
    """Normalize hook payload from any CLI format and optionally truncate transcript.

    Normalization:
    - Claude Code: hook_event_name, session_id, tool_name (snake_case)
    - Gemini CLI: type, sessionId, toolName (camelCase)

    Transcript Truncation (configurable):
    - session_transcript can be 200MB+ in long sessions
    - Hooks only search recent patterns (stage markers, justification tags)
    - Truncate to last ~64KB by default (saves memory, speeds pattern search)
    - Can disable via truncate_transcript=False or AUTORUN_NO_TRUNCATE=1 env var

    When to disable truncation:
    - CLI commands needing full session history (export, analysis, debugging)
    - Custom hooks that need access to old messages
    - Diagnostic/troubleshooting scenarios

    Args:
        payload: Raw hook payload from Claude Code or Gemini CLI
        truncate_transcript: If True, truncate to ~64KB (default: True for hooks)

    Returns:
        dict: Normalized payload with optionally truncated transcript
    """
    from .config import detect_cli_type

    cli_type = detect_cli_type(payload)
    platform = platform_for(cli_type)

    # Map the selected harness CLI's event name to autorun's dispatcher event.
    raw_event = payload.get("hook_event_name") or payload.get("type", "")
    event = to_autorun_event(raw_event, cli_type)
    if (
        raw_event == platform.first_model_invocation_event
        and platform.first_model_invocation_index_field
        and payload.get(platform.first_model_invocation_index_field) == 0
    ):
        event = "UserPromptSubmit"

    # Get session ID (Gemini uses sessionId; Antigravity uses conversationId).
    session_id = (
        payload.get("sessionId")
        or payload.get("session_id")
        or payload.get("conversationId")
        or "unknown"
    )

    logger.debug(f"normalize_hook_payload: raw_event={raw_event}, event={event}, session_id={session_id}")

    # Get transcript
    transcript = payload.get("session_transcript", [])

    # Check if truncation disabled globally via env var
    if os.environ.get("AUTORUN_NO_TRUNCATE") == "1":
        truncate_transcript = False

    # Truncate to recent messages if enabled (memory optimization)
    # Default: enabled for hooks (saves memory, they only need recent patterns)
    # Disable for: CLI commands, debugging, full history analysis
    #
    # STRATEGY: Prioritize size limit (64KB hard cap) over message count.
    # This prevents memory bloat from sessions with huge individual messages.
    if truncate_transcript and transcript and len(transcript) > 20:
        # Try last 20 messages first (fast path for normal-sized messages)
        recent_20 = transcript[-20:]
        size_20 = len(json.dumps(recent_20))

        if size_20 <= 64 * 1024:
            # Last 20 fit in 64KB - use them (common case)
            transcript = recent_20
            logger.debug(f"Truncated transcript: {len(payload['session_transcript'])} → 20 messages ({size_20 // 1024}KB)")
        else:
            # Last 20 too large - accumulate from end with STRICT 64KB limit
            # Prioritize size over count (some messages are huge)
            truncated = []
            size_estimate = 0
            for msg in reversed(transcript):
                msg_size = len(json.dumps(msg))
                # STRICT: Stop if adding would exceed 64KB (even if < 5 messages)
                # We need size limit more than message count - one message is enough
                # if it contains the patterns we search for
                if size_estimate + msg_size > 64 * 1024:
                    if len(truncated) == 0:
                        # Edge case: First message itself > 64KB
                        # Keep it anyway (we need at least one message)
                        truncated.insert(0, msg)
                    break
                truncated.insert(0, msg)
                size_estimate += msg_size

            transcript = truncated
            logger.debug(f"Truncated huge messages: {len(payload.get('session_transcript', []))} → {len(truncated)} messages ({size_estimate // 1024}KB)")

    from .platforms import forwarded_harness_entrypoint, hook_payload_cwd, host_task_list_tool, normalize_tool_payload

    harness_env = payload.get("autorun_harness_env")
    tool_name, tool_input_envelopes = normalize_tool_payload(payload, cli_type)
    tool_input = tool_input_envelopes[0]

    transcript_path = payload.get("transcript_path") or payload.get("transcriptPath")

    raw_active_tools = payload.get("active_tools")
    active_tools = None
    if isinstance(raw_active_tools, list) and all(
        isinstance(name, str) and bool(name.strip())
        for name in raw_active_tools
    ):
        active_tools = frozenset(name.strip() for name in raw_active_tools)
    if active_tools is None and not payload.get("agent_id"):
        # A harness that reports no tool list may still have switched its task
        # tools on in a way the hook process can see. The set then names only
        # those task tools: it is evidence for task gates, not an inventory.
        # Main sessions only: a subagent inherits the parent's environment but
        # may be defined without the task tools (a Claude custom agent's
        # `tools:` list), so for it the switch proves nothing.
        from .platforms import task_tools_proven_by_switch

        active_tools = task_tools_proven_by_switch(cli_type, harness_env)
        if active_tools is None:
            active_tools = task_tools_proven_by_settings(cli_type, payload.get("cwd"))

    return {
        "cli_type": cli_type,
        "hook_event_name": event,
        "session_id": session_id,
        # PreCompact sends what the user typed after `/compact` as
        # custom_instructions and the kind of compaction as trigger.
        "prompt": (
            payload.get(platform.prompt_payload_field)
            or payload.get("prompt", "")
            or (payload.get("custom_instructions") or "" if event == "PreCompact" else "")
        ),
        "tool_name": tool_name,
        "tool_input": tool_input,
        "tool_input_envelopes": tool_input_envelopes,
        "tool_result": payload.get("tool_response") or payload.get("tool_result") or payload.get("toolResult"),
        "session_transcript": transcript,
        "permission_mode": payload.get("permission_mode", "default"),
        "source": payload.get("trigger") if event == "PreCompact" else payload.get("source", "startup"),
        # Both Claude Code and Codex include agent_id only for hooks fired
        # inside a subagent. agent_type may also describe a main --agent
        # session, so it must never be used alone as the discriminator.
        "agent_id": payload.get("agent_id"),
        "agent_type": payload.get("agent_type"),
        # Who wrote the prompt, from a bridge frame (resolve_prompt_author).
        # A hook harness's typed prompt carries no such field.
        "prompt_author": payload.get("prompt_author"),
        # Effective model-facing tools when an in-process bridge can report
        # them. None means unknown; an empty frozenset means known-empty.
        "active_tools": active_tools,
        # The task-list tool a host application (the Claude desktop app) gives
        # this session instead of the harness's task tools, or None.
        "host_task_list_tool": host_task_list_tool(cli_type, harness_env),
        # A host's environment marker, else the one an in-process bridge puts
        # in its frame (Pi's run mode, sent only from its `input` event).
        "harness_entrypoint": forwarded_harness_entrypoint(platform, harness_env)
        or (payload.get("harness_entrypoint") if isinstance(payload.get("harness_entrypoint"), str) else None)
        or None,
        # Current Claude Code Stop payload fields (v2.1.145+). Preserve them
        # without interpretation so Stop policies can prefer structured state
        # over transcript inference while older harnesses keep safe defaults.
        "stop_hook_active": bool(payload.get("stop_hook_active", False)),
        "last_assistant_message": payload.get("last_assistant_message", ""),
        "background_tasks": payload.get("background_tasks") or [],
        "session_crons": payload.get("session_crons") or [],
        "fully_idle": payload.get("fullyIdle"),
        # Expanded at normalise time so downstream consumers can read a filesystem-ready path.
        "transcript_path": os.path.expanduser(transcript_path) if transcript_path else None,
        # The latest response's usage record, from a bridge with no transcript
        # file to name (OpenCode's plugin). None when the frame has none.
        "last_response_usage": (
            payload["last_response_usage"] if isinstance(payload.get("last_response_usage"), dict) else None
        ),
        "cwd": hook_payload_cwd(payload),
        # Codex SubagentStop keeps the parent's transcript in transcript_path
        # and identifies the child transcript separately. Preserve both: the
        # task lifecycle uses the child path as a legacy identity fallback
        # when agent_id is unavailable.
        "agent_transcript_path": (
            os.path.expanduser(payload["agent_transcript_path"])
            if payload.get("agent_transcript_path")
            else None
        ),
    }


def coerce_tool_result_to_str(tool_result) -> str:
    """Coerce tool_result to string for text search / regex extraction.

    Claude Code sends tool_result as dict/list for Task tools (PostToolUse).
    plan_export.py:106 documents this: "tool_result may be string or dict".
    Without coercion, re.search(pattern, dict) or str.lower() raises TypeError.
    """
    if isinstance(tool_result, str):
        return tool_result
    if isinstance(tool_result, (dict, list)):
        return json.dumps(tool_result)
    return str(tool_result) if tool_result else ""


# === THREAD-SAFE DB WRAPPER (In-memory cache layer for daemon performance) ===
def _attach_state_failure_notice(response, ctx, message: str) -> dict:
    """Add a failure notice to an already-built hook response.

    Used when persistence fails after the handlers have run, so there is no
    longer a chain to accumulate a notification into.

    The notice is shaped by the target harness's own wire contract rather
    than written out by hand. Harnesses differ in where human text and
    model-visible text belong, and one of them accepts no hook response at
    all; inventing Claude's field layout for all of them would either be
    stripped by validation or, worse, attach fields to a response the harness
    does not expect. Whatever the handlers already put in those fields is
    appended to, not replaced, because it is still true.
    """
    result = dict(response) if isinstance(response, dict) else {}

    from .platforms import get_platform

    platform = get_platform(ctx.cli_type)
    if platform is not None and platform.schema_type == "none":
        # This harness reads no hook response, so there is nowhere to put the
        # notice. The log keeps the record; the failure is logged before this
        # is called.
        return result

    protocol = platform.hook_protocol if platform else _PLATFORMS["claude"].hook_protocol

    existing_human = result.get("systemMessage") or ""
    existing_ai = (result.get("hookSpecificOutput") or {}).get("additionalContext") or ""

    shaped = protocol.context_response(
        event_name=to_harness_cli_event(ctx.event, ctx.cli_type),
        system_message=f"{existing_human}\n{message}".strip(),
        root_reason="",
        additional_context=f"{existing_ai}\n{message}".strip(),
    )
    if not shaped:
        # A harness that carries no hook response has nowhere to put this. The
        # log is then the only record, which is why the failure is logged
        # before this is called.
        return result

    for field_name in ("systemMessage", "hookSpecificOutput"):
        if field_name in shaped:
            if field_name == "hookSpecificOutput":
                result[field_name] = {**(result.get(field_name) or {}), **shaped[field_name]}
            else:
                result[field_name] = shaped[field_name]
    return validate_hook_response(ctx.event, result, ctx.cli_type)


def report_state_persistence_failure(ctx, fields, session_id: str, error: Exception) -> None:
    """Say out loud that state a handler set was never stored.

    Sent to the caller as well as the user. The caller is the only party that
    still knows what it was trying to record and can repeat it; the user is
    the one who will otherwise meet the consequences later, with nothing
    connecting them to this moment.

    Contention is reported too, never hidden, but it is not described as data
    loss. Concurrent hooks exceed the lock budget routinely -- measured at 8 and
    16 concurrent processes on two CPUs -- and telling a user their value "has
    been discarded" when the write never started sends them looking for damage
    that does not exist.
    """
    named = ", ".join(str(field) for field in fields) or "state"
    if state_failure_is_contention(error):
        message = (
            f"⚠️ autorun could not take the state lock for {named} in session "
            f"{session_id}: {error}. Nothing was read or written, so no value "
            "was lost or half-applied; the update simply did not happen. "
            "Re-issue the change if it still matters."
        )
    else:
        message = (
            f"⚠️ autorun could not save {named} for session {session_id}: "
            f"{error}. The value has been discarded rather than kept in "
            "memory, so nothing is pretending it was saved. Re-issue the "
            "change if it still matters."
        )
    try:
        ctx.add_chain_notification(message, channel="both")
    except Exception as notify_error:  # noqa: BLE001 - reporting must not block
        logger.warning("Could not report a state persistence failure: %s", notify_error)


class ThreadSafeDB:
    """
    Thread-safe in-memory cache on top of session_manager.py's persistent storage.

    Architecture (3 layers for optimal performance):
        1. EventContext: Magic syntax (ctx.file_policy)
        2. ThreadSafeDB: In-memory cache (daemon lifetime, fast reads)
        3. session_state(): Persistent filelock+JSON with RAII locks (survives daemon restart)

    Attributes:
        _lock: RLock for thread-safe access
        _cache: In-memory dict cache

    Behavior:
        - First access hydrates the session from durable storage
        - Subsequent reads use the synchronized in-process cache
        - Daemon restart rebuilds the cache from durable storage
    """

    def __init__(
        self,
        state_timeout: float = HOOK_STATE_LOCK_TIMEOUT,
        volatile_max_entries: int = VOLATILE_MAX_ENTRIES,
        volatile_max_bytes: int = VOLATILE_MAX_BYTES,
        volatile_max_age_seconds: float = VOLATILE_MAX_AGE_SECONDS,
        persist_volatile_state: bool = False,
    ):
        self._lock = threading.RLock()
        self._cache: Dict[str, Any] = {}
        # Cached keys grouped by every prefix that `startswith(prefix + ":")`
        # would match. Protected by `self._lock`, like `_cache`; only
        # `_cache_put` and `_cache_pop` may change `_cache` or this index.
        self._cache_index: Dict[str, Set[str]] = {}
        self._loaded_sessions: Set[str] = set()
        self._state_timeout = state_timeout
        self._batch = threading.local()
        # Advisory entries, oldest first, with the age and size used to
        # enforce the limits below. Durable keys never appear here, so
        # eviction cannot reach a value some decision depends on.
        self._volatile: "OrderedDict[str, tuple[float, int]]" = OrderedDict()
        self._volatile_max_entries = volatile_max_entries
        self._volatile_max_bytes = volatile_max_bytes
        self._volatile_max_age_seconds = volatile_max_age_seconds
        self._volatile_bytes = 0
        # Volatile keys whose value hides one storage may hold: only their
        # eviction needs the session re-read.
        self._shadowing: set[str] = set()
        # "Advisory, in memory" is only meaningful while something outlives one
        # hook. Without a daemon each hook is its own process, so an advisory
        # value would be discarded before anything could read it back — a
        # countdown kept that way never advances past one. Direct mode
        # therefore persists it instead.
        self._persist_volatile_state = persist_volatile_state

    def _split_key(self, key: str) -> tuple[str, str]:
        """Split a magic-state key into session id and field name."""
        parts = key.rsplit(":", 1)
        session_id = parts[0] if len(parts) > 1 else "__default__"
        field = parts[-1]
        return session_id, field

    @staticmethod
    def _cache_index_ids(key: str) -> List[str]:
        """Every id whose `f"{id}:"` prefix `key` starts with."""
        ids = []
        colon = key.find(":")
        while colon != -1:
            ids.append(key[:colon])
            colon = key.find(":", colon + 1)
        return ids

    def _cache_put(self, key: str, value: Any) -> None:
        """Store one cached value and index the key. Caller holds `self._lock`.

        The index lists a key under the text before each ":" in it, the exact
        set of ids `key.startswith(f"{id}:")` accepts. That reproduces the
        old full scan even when session ids or fields contain ":".
        """
        if key not in self._cache:
            for owner in self._cache_index_ids(key):
                self._cache_index.setdefault(owner, set()).add(key)
        self._cache[key] = value

    def _cache_pop(self, key: str) -> None:
        """Drop one cached value and its index entries. Caller holds `self._lock`."""
        if key not in self._cache:
            return
        del self._cache[key]
        for owner in self._cache_index_ids(key):
            keys = self._cache_index.get(owner)
            if keys is not None:
                keys.discard(key)
                if not keys:
                    del self._cache_index[owner]

    def _batch_depth(self) -> int:
        return int(getattr(self._batch, "depth", 0))

    def get(self, key: str, default=None, *, timeout: float | None = None) -> Any:
        """Hydrate one session once, then serve present and missing fields from memory."""
        dirty = getattr(self._batch, "dirty", {})
        if self._batch_depth() > 0 and key in dirty:
            return dirty[key]
        with self._lock:
            if key in self._cache:
                if self._volatile_entry_expired(key):
                    self._drop_volatile(key)
                else:
                    return self._cache[key]

            session_id, field = self._split_key(key)
            if session_id in self._loaded_sessions:
                return default

            try:
                with session_state(
                    session_id,
                    timeout=self._state_timeout if timeout is None else timeout,
                ) as state:
                    self._publish_hydrated(session_id, state.items())
                self._loaded_sessions.add(session_id)
                field_key = f"{session_id}:{field}"
                return self._cache[field_key] if field_key in self._cache else default
            except SessionStateError:
                self._loaded_sessions.discard(session_id)
                raise
            except Exception as exc:
                self._loaded_sessions.discard(session_id)
                raise SessionBackendError(
                    f"Could not read persistent state for {key!r}: {exc}"
                ) from exc

    def get_stored(self, key: str, default=None, *, timeout: float | None = None) -> Any:
        """Read one field from storage, not the cache, and refresh the cache.

        For state that another process may change while this daemon runs: the
        hook's in-process fallback and a daemon overlapping a restart both
        write storage directly. Takes no cache lock while reading and no
        storage write slot, so it costs one indexed read on SQLite.
        """
        from .session_manager import MISSING, get_session_manager

        session_id, field = self._split_key(key)
        try:
            value = get_session_manager().read_field(
                session_id, field, MISSING,
                timeout=self._state_timeout if timeout is None else timeout,
            )
        except SessionStateError:
            raise
        except Exception as exc:
            raise SessionBackendError(f"Could not read persistent state for {key!r}: {exc}") from exc
        with self._lock:
            if key not in self._volatile and session_id in self._loaded_sessions:
                if value is MISSING:
                    self._cache_pop(key)
                else:
                    self._cache_put(key, value)
        return default if value is MISSING else value

    def set(self, key: str, value: Any, *, timeout: float | None = None):
        """Set value in both memory cache and persistent JSON store."""
        # Deep copy only mutable types for clean serialization
        if isinstance(value, (list, dict, set)):
            value = copy.deepcopy(value)

        if self._batch_depth() > 0:
            # One dispatch may read its own staged value, but another daemon
            # thread must continue to see the last durable value until commit.
            self._batch.dirty[key] = value
            return StateWriteStatus.STAGED

        with self._lock:
            # Persist to JSON via session_state() RAII wrapper
            self._persist_many({key: value}, timeout=timeout)
            return StateWriteStatus.DURABLE

    def update(
        self,
        key: str,
        updater: Callable[[Any], Any],
        default=None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Atomically update one field and synchronize the daemon cache.

        Unlike plain ``set`` calls, read-modify-write operations are immediate
        transaction boundaries even inside ``batch_writes``. Deferring the
        updater lets concurrent hook processes all read the same old value and
        claim the same one-shot operation before their later flushes serialize.
        """
        session_id, field = self._split_key(key)
        with self._lock:
            dirty = getattr(self._batch, "dirty", {})
            has_staged_value = self._batch_depth() > 0 and key in dirty
            try:
                with session_state(
                    session_id,
                    timeout=self._state_timeout if timeout is None else timeout,
                ) as state:
                    current = dirty[key] if has_staged_value else state.get(field, default)
                    if isinstance(current, (list, dict, set)):
                        current = copy.deepcopy(current)
                    value = updater(current)
                    persisted = copy.deepcopy(value) if isinstance(value, (list, dict, set)) else value
                    state[field] = persisted
                    # The session is marked loaded below, after which get()
                    # answers a missing key with its default, so every field
                    # read here must be cached -- but only once the save below
                    # has committed. Publishing inside this block cached a
                    # value whose save then failed with OSError (disk full),
                    # which no SessionStateError handler removes.
                    hydrated = (
                        dict(state.items())
                        if session_id not in self._loaded_sessions
                        else {}
                    )
            except Exception as exc:
                # Any failure, raw sqlite3/OSError included, as set() and get()
                # report it. The key may also be tracked as volatile: drop that
                # too, or hydration would keep skipping the stored value.
                self._drop_volatile_bookkeeping(key)
                self._cache_pop(key)
                self._loaded_sessions.discard(session_id)
                if isinstance(exc, SessionPersistenceError):
                    raise
                raise SessionPersistenceError(f"State update was not saved for {session_id} ({field}): {exc}") from exc
            if has_staged_value:
                dirty.pop(key, None)
            self._publish_hydrated(session_id, hydrated.items())
            self._cache_put(key, persisted)
            self._loaded_sessions.add(session_id)
            return copy.deepcopy(value) if isinstance(value, (list, dict, set)) else value

    def set_volatile(self, key: str, value: Any) -> None:
        """Set bounded advisory state without persistent JSON I/O.

        Falls through to a durable write when nothing outlives this process,
        because otherwise the value is gone before it can be read again.
        """
        if self._persist_volatile_state:
            self.set(key, value)
            return
        if isinstance(value, (list, dict, set)):
            value = copy.deepcopy(value)
        with self._lock:
            self._note_shadowing(key)
            self._cache_put(key, value)
            self._track_volatile(key, value)

    def update_volatile(self, key: str, updater: Callable[[Any], Any], default=None) -> Any:
        """Atomically update advisory state in the daemon cache only.

        Hydrate the session first so a daemon restart resumes from the latest
        durable checkpoint. Callers must persist correctness- or safety-critical
        transitions separately; this path is for counters between checkpoints.

        Without a daemon there are no "between checkpoints": every hook is a
        new process, so the update is made durable instead. A counter that
        resets on every read never reaches any threshold, which silently
        disables whatever it was counting toward.
        """
        if self._persist_volatile_state:
            return self.update(key, updater, default)
        with self._lock:
            current = self.get(key, default)
            if isinstance(current, (list, dict, set)):
                current = copy.deepcopy(current)
            value = updater(current)
            cached = copy.deepcopy(value) if isinstance(value, (list, dict, set)) else value
            self._note_shadowing(key)
            self._cache_put(key, cached)
            self._track_volatile(key, cached)
            return copy.deepcopy(value) if isinstance(value, (list, dict, set)) else value

    # --- bounded advisory memory ------------------------------------------

    def volatile_entry_count(self) -> int:
        """Advisory entries currently held."""
        with self._lock:
            return len(self._volatile)

    def volatile_byte_estimate(self) -> int:
        """Approximate bytes held by advisory entries."""
        with self._lock:
            return self._volatile_bytes

    @staticmethod
    def _estimate_bytes(value: Any) -> int:
        """Rough size of one advisory value.

        Deliberately approximate: the limit exists to stop unbounded growth,
        and an exact measurement would cost more than the value it guards.
        """
        try:
            return len(json.dumps(value, default=str))
        except (TypeError, ValueError):
            return len(repr(value))

    def _track_volatile(self, key: str, value: Any) -> None:
        """Record an advisory entry and enforce the configured limits."""
        size = self._estimate_bytes(value)
        previous = self._volatile.pop(key, None)
        if previous is not None:
            self._volatile_bytes -= previous[1]
        self._volatile[key] = (time.monotonic(), size)
        self._volatile_bytes += size
        self._evict_volatile_over_limits()

    def _volatile_entry_expired(self, key: str) -> bool:
        entry = self._volatile.get(key)
        if entry is None:
            return False
        return (time.monotonic() - entry[0]) > self._volatile_max_age_seconds

    def _drop_volatile_bookkeeping(self, key: str) -> None:
        """Stop treating a key as advisory, leaving its cached value in place."""
        entry = self._volatile.pop(key, None)
        if entry is not None:
            self._volatile_bytes -= entry[1]
        self._shadowing.discard(key)

    def _note_shadowing(self, key: str) -> None:
        """Record that a volatile write hides a value storage may hold.

        True when a durable value is cached for the key, or when the session
        was never read, so what storage holds is unknown.
        """
        session_id = self._split_key(key)[0]
        if (key in self._cache and key not in self._volatile) or session_id not in self._loaded_sessions:
            self._shadowing.add(key)

    def _drop_volatile(self, key: str) -> None:
        """Forget an advisory entry entirely.

        When the value hid a stored one (see _note_shadowing), the session is
        no longer fully cached and the next read goes back to storage. Other
        evictions keep the session cached: re-reading for every one turned
        the volatile limit into a storage read per call once exceeded.
        """
        shadowed = key in self._shadowing
        self._drop_volatile_bookkeeping(key)
        self._cache_pop(key)
        if shadowed:
            self._loaded_sessions.discard(self._split_key(key)[0])

    def _publish_hydrated(self, session_id: str, items) -> None:
        """Cache fields read from storage, keeping any live advisory value.

        A volatile value is newer than the stored one by construction, so
        loading the session's other fields must not put the stored one back.
        """
        for field, value in items:
            key = f"{session_id}:{field}"
            if key in self._volatile:
                self._shadowing.add(key)
            else:
                self._cache_put(key, value)

    def _evict_volatile_over_limits(self) -> None:
        """Discard the oldest advisory entries until the limits are met.

        Only keys recorded as advisory are eligible. A durable value evicted
        here would be silently reconstructed from disk at best, and at worst
        change what the daemon allows or blocks.
        """
        now = time.monotonic()
        # ORDERING INVARIANT: `_track_volatile` pops a key before reinserting
        # it, so this OrderedDict is in ascending order of last write and
        # expired entries are always a prefix. Stopping at the first live entry
        # makes the sweep cost proportional to what it removes rather than to
        # how many entries the daemon happens to hold.
        #
        # REQUIREMENT: anything that reorders `_volatile` without preserving
        # write order breaks this and must update the sweep too. The previous
        # version materialized a list over every entry on every advisory write,
        # which runs on the hook path, so the cost of one write grew with how
        # busy the daemon had been. Pinned by
        # test_volatile_state_bounds.py::test_the_age_sweep_visits_only_the_expired_prefix
        # and ::test_the_prefix_sweep_drops_exactly_what_a_full_scan_would.
        expired = []
        for key, (written, _size) in self._volatile.items():
            if (now - written) <= self._volatile_max_age_seconds:
                break
            expired.append(key)
        for key in expired:
            self._drop_volatile(key)

        while len(self._volatile) > self._volatile_max_entries or self._volatile_bytes > self._volatile_max_bytes:
            oldest, _entry = next(iter(self._volatile.items()))
            self._drop_volatile(oldest)

    @contextlib.contextmanager
    def synchronized_session(self, session_id: str):
        """Serialize direct persistence for one session against daemon state.

        Hook threads share one pool, so several handlers can reach the state
        file for the same session at the same instant and contend for a lock
        budget measured in fractions of a second. Holding this lock across the
        file lock makes them queue instead of race — the same ordering
        ``update`` and ``_persist_many`` already rely on.
        """
        with self._lock:
            try:
                yield
            finally:
                # Only sessions the cache actually holds can go stale. Skipping
                # the rest keeps callers that own a private key space (task
                # lifecycle state, for one) from paying a file read per write.
                if self._has_cached_fields(session_id):
                    self._refresh_session_cache(session_id)

    def _has_cached_fields(self, session_id: str) -> bool:
        """True when the daemon cache holds anything for this session."""
        if session_id in self._loaded_sessions:
            return True
        return session_id in self._cache_index

    def _refresh_session_cache(self, session_id: str) -> None:
        """Re-read one session so cached fields match what is on disk."""
        for key in [key for key in self._cache_index.get(session_id, ()) if key not in self._volatile]:
            self._cache_pop(key)
        self._loaded_sessions.discard(session_id)
        try:
            with session_state(session_id, timeout=self._state_timeout) as state:
                self._publish_hydrated(session_id, state.items())
            self._loaded_sessions.add(session_id)
        except Exception as e:
            logger.warning(
                "ThreadSafeDB could not refresh %r after external mutation: %s",
                session_id,
                e,
            )

    @contextlib.contextmanager
    def batch_writes(self, *, timeout: float | None = None):
        """Batch magic-state writes made by one hook dispatch.

        Handlers still observe their writes through the daemon cache immediately,
        but persistence is grouped by session and flushed once on dispatch exit.
        This avoids one full JSON read/write/fsync per magic attribute on
        PostToolUse chains while preserving daemon-restart persistence when the
        shared state lock is available.
        """
        if self._batch_depth() == 0:
            self._batch.dirty = {}
            self._batch.timeout = timeout
        self._batch.depth = self._batch_depth() + 1
        try:
            yield
        finally:
            self._batch.depth = self._batch_depth() - 1
            if self._batch_depth() == 0:
                dirty = getattr(self._batch, "dirty", {})
                self._batch.dirty = {}
                if dirty:
                    # Raises if any group failed, after removing those keys
                    # from the cache. The dispatch that opened the batch turns
                    # that into a report on the response.
                    self._persist_many(
                        dict(dirty), timeout=getattr(self._batch, "timeout", None)
                    )
                self._batch.timeout = None

    def _persist_many(
        self, values: Dict[str, Any], *, timeout: float | None = None
    ) -> None:
        """Write cached values through to storage, or disown them.

        A failure here used to be logged and otherwise ignored, which left the
        cache serving a value storage had refused. Every later reader in this
        process then saw one thing while another process, and this one after a
        restart, saw another, with nothing to say which was right.

        So a failure now does two things: the affected keys are removed from
        the cache, sending the next read back to storage, and the failure is
        raised. Callers on hook paths report it rather than propagating it —
        state bookkeeping is not worth failing a tool call over — but nothing
        may treat the write as though it landed.
        """
        with self._lock:
            grouped: Dict[str, Dict[str, Any]] = {}
            # Every value is written, even one the cache already holds: the
            # cache cannot see writes made outside it (another process, a
            # direct session_state() caller), so equality proves nothing.
            for key, value in values.items():
                session_id, field = self._split_key(key)
                grouped.setdefault(session_id, {})[field] = value

            failures = []
            for session_id, fields in grouped.items():
                try:
                    with session_state(
                        session_id,
                        timeout=self._state_timeout if timeout is None else timeout,
                    ) as state:
                        for field, value in fields.items():
                            state[field] = value
                except Exception as e:
                    for field in fields:
                        self._drop_volatile_bookkeeping(f"{session_id}:{field}")
                        self._cache_pop(f"{session_id}:{field}")
                    # The session is no longer known to be fully hydrated, so the
                    # next read must go back to storage rather than concluding a
                    # missing field was never set.
                    self._loaded_sessions.discard(session_id)
                    failures.append((session_id, sorted(fields), e))
                    continue

                # Publish only after the durable transaction commits. Holding
                # the cache lock across both operations makes the last cache
                # writer the same transaction as the last storage writer.
                for field, value in fields.items():
                    key = f"{session_id}:{field}"
                    self._cache_put(key, value)
                    self._drop_volatile_bookkeeping(key)

            if failures:
                described = "; ".join(f"{session_id} ({', '.join(fields)}): {error}" for session_id, fields, error in failures)
                raise SessionPersistenceError(f"State was not saved and has been dropped from memory: {described}") from failures[0][2]


_HISTORY_IDENTITY_DIGEST_BYTES = 16
_UNRESOLVED_SESSION_KEYS = frozenset({"", "unknown", "default_session", "direct-mode", "unresolved"})
SessionIdentityAuthority = Literal[
    "explicit-shared",
    "history",
    "payload",
    "process-birth",
    "weak-process",
    "unresolved",
]


@dataclass(frozen=True, slots=True)
class ResolvedSessionIdentity:
    """State key plus evidence strength; opaque keys are never reparsed."""

    key: str
    authority: SessionIdentityAuthority

    @property
    def may_grant_task_pause(self) -> bool:
        return self.authority in {"explicit-shared", "history", "payload"}


def _canonical_transcript_token(transcript_path: str) -> str:
    canonical = str(Path(transcript_path).expanduser().resolve(strict=False))
    return hashlib.blake2b(
        canonical.encode("utf-8"),
        digest_size=_HISTORY_IDENTITY_DIGEST_BYTES,
    ).hexdigest()


def _discover_transcript_paths(pid: int) -> tuple[str, ...]:
    """Return deterministic canonical transcript candidates for one process."""
    import platform

    candidates: set[str] = set()
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return ()
    if platform.system() == "Linux":
        try:
            for fd in Path(f"/proc/{pid}/fd").iterdir():
                target = str(fd.readlink())
                if target.endswith(".jsonl") and ".claude" in target:
                    candidates.add(str(Path(target).expanduser().resolve(strict=False)))
        except (PermissionError, FileNotFoundError, OSError):
            return ()
    elif platform.system() == "Darwin":
        try:
            result = subprocess.run(
                ["lsof", "-p", str(pid), "-Fn"],
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=2.0,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return ()
        for line in result.stdout.splitlines():
            path = line[1:] if line.startswith("n") else ""
            if path.endswith(".jsonl") and ".claude" in path:
                candidates.add(str(Path(path).expanduser().resolve(strict=False)))
    return tuple(sorted(candidates))


def resolve_session_identity(
    *,
    pid: int | None,
    process_started_at_units: int | None,
    fallback_id: str,
    transcript_path: str | None = None,
    use_history_identity: bool | None = None,
) -> ResolvedSessionIdentity:
    """Resolve a state key without confusing process identity with a session."""
    if explicit_id := os.environ.get("AUTORUN_SESSION_ID"):
        return ResolvedSessionIdentity(
            key=f"explicit:{explicit_id}",
            authority="explicit-shared",
        )

    use_history = os.environ.get("AUTORUN_USE_IDENTITY") == "1" if use_history_identity is None else use_history_identity
    if use_history:
        candidates = (transcript_path,) if transcript_path else _discover_transcript_paths(pid or 0)
        if len(candidates) == 1:
            return ResolvedSessionIdentity(
                key=f"history:{_canonical_transcript_token(candidates[0])}",
                authority="history",
            )

    normalized_fallback = fallback_id.strip() if isinstance(fallback_id, str) else ""
    if normalized_fallback not in _UNRESOLVED_SESSION_KEYS:
        return ResolvedSessionIdentity(
            key=normalized_fallback,
            authority="payload",
        )

    has_process_birth = (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
        and isinstance(process_started_at_units, int)
        and not isinstance(process_started_at_units, bool)
        and process_started_at_units > 0
    )
    if has_process_birth:
        return ResolvedSessionIdentity(
            key=f"pid-birth:{pid}:{process_started_at_units}",
            authority="process-birth",
        )
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return ResolvedSessionIdentity(key=f"pid:{pid}", authority="weak-process")
    return ResolvedSessionIdentity(key="unresolved", authority="unresolved")


# === LAZY TRANSCRIPT ===
class LazyTranscript:
    """
    Lazy string conversion for session_transcript.
    Converts to string only when a handler actually searches the transcript.

    Usage:
        transcript = LazyTranscript(ctx.session_transcript)
        if transcript.contains("AUTOFILE_JUSTIFICATION"):
            ...
    """

    __slots__ = ("_raw", "_text", "_converted")

    def __init__(self, raw_transcript: List[Dict[str, Any]]):
        self._raw = raw_transcript
        self._text: Optional[str] = None
        self._converted = False

    @property
    def text(self) -> str:
        if not self._converted:
            self._text = json.dumps(self._raw) if self._raw else ""
            self._converted = True
        return self._text or ""

    def contains(self, pattern: str) -> bool:
        """Case-insensitive substring search."""
        return pattern.lower() in self.text.lower()

    @staticmethod
    def _content_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                value = block.get("text")
                if not isinstance(value, str):
                    value = block.get("content")
                if isinstance(value, str):
                    parts.append(value)
        return "\n".join(parts)

    def latest_assistant_message(self) -> tuple[str, str] | None:
        """Return stable identity and text for only the newest assistant turn.

        This avoids serializing or scanning the retained transcript for
        event-like markers. Provider message ids win; otherwise transcript
        position plus a content digest distinguishes a genuinely new repeated
        message from replay of an old one.
        """
        for index in range(len(self._raw) - 1, -1, -1):
            entry = self._raw[index]
            if not isinstance(entry, dict):
                continue
            message = entry.get("message") if isinstance(entry.get("message"), dict) else entry
            role = entry.get("role") or entry.get("type") or message.get("role")
            if str(role).lower() != "assistant":
                continue
            text = self._content_text(message.get("content"))
            provider_id = entry.get("id") or entry.get("message_id") or message.get("id") or message.get("message_id")
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            identity = f"id:{provider_id}" if provider_id else f"index:{index}:{digest}"
            return identity, text
        return None


# === MAGIC STATE CONTEXT ===
# =============================================================================
# HOOK SCHEMAS & VALIDATION
# =============================================================================
# Documentation References:
# - Claude Code Hooks: https://code.claude.com/docs/en/hooks
# - Gemini CLI Hooks:   https://geminicli.com/docs/hooks/reference/
# - Claude Schema:     https://code.claude.com/docs/en/hooks#json-output
# =============================================================================
# Strict filtering prevents "Invalid input" errors in Claude Code.
# Gemini CLI is more lenient but we maintain its fields for compatibility.
# =============================================================================
HOOK_SCHEMAS = {
    "PreToolUse": {
        "root": {"continue", "stopReason", "suppressOutput", "systemMessage", "decision", "permissionDecision", "reason", "hookSpecificOutput"},
        "hso": {"hookEventName", "permissionDecision", "permissionDecisionReason", "updatedInput", "additionalContext"},
    },
    "UserPromptSubmit": {
        "root": {"continue", "stopReason", "suppressOutput", "systemMessage", "decision", "reason", "hookSpecificOutput"},
        "hso": {"hookEventName", "additionalContext"},
    },
    "PostToolUse": {
        "root": {"continue", "stopReason", "suppressOutput", "systemMessage", "decision", "reason", "hookSpecificOutput"},
        "hso": {"hookEventName", "additionalContext"},
    },
    "SessionStart": {
        "root": {"continue", "stopReason", "suppressOutput", "systemMessage", "hookSpecificOutput"},
        "hso": {"hookEventName", "additionalContext"},
    },
    # Only a block has output: an allow's stdout would become compaction
    # instructions (see EventContext.respond, PATHWAY 2b).
    "PreCompact": {"root": {"decision", "reason"}, "hso": set()},
    "Stop": {
        "root": {
            "continue",
            "stopReason",
            "suppressOutput",
            "systemMessage",
            "decision",
            "reason",
            "hookSpecificOutput",
        },
        "hso": {"hookEventName", "additionalContext"},
    },
    "SubagentStop": {
        "root": {
            "continue",
            "stopReason",
            "suppressOutput",
            "systemMessage",
            "decision",
            "reason",
            "hookSpecificOutput",
        },
        "hso": {"hookEventName", "additionalContext"},
    },
    # The verdict is hookSpecificOutput.decision {behavior, message, ...};
    # there is no root decision and no permissionDecision for this event.
    # https://code.claude.com/docs/en/hooks#permissionrequest-decision-control
    "PermissionRequest": {
        "root": {"continue", "stopReason", "suppressOutput", "systemMessage", "hookSpecificOutput"},
        "hso": {"hookEventName", "decision"},
    },
}

CODEX_COMMON_ROOT_FIELDS = frozenset({"continue", "stopReason", "suppressOutput", "systemMessage"})
CODEX_CONTEXT_HSO_FIELDS = frozenset({"hookEventName", "additionalContext"})
CODEX_PRETOOLUSE_ROOT_FIELDS = frozenset({"systemMessage", "decision", "reason", "hookSpecificOutput"})
CODEX_PRETOOLUSE_HSO_FIELDS = frozenset(
    {
        "hookEventName",
        "permissionDecision",
        "permissionDecisionReason",
        "additionalContext",
        "updatedInput",
    }
)


def _codex_hook_fields(event: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return Codex-supported root and hookSpecificOutput fields for an event."""
    if event == "PreToolUse":
        return CODEX_PRETOOLUSE_ROOT_FIELDS, CODEX_PRETOOLUSE_HSO_FIELDS
    if event == "PermissionRequest":
        # Codex documents only systemMessage among the common fields here and
        # fails the hook on any stopReason (codex-rs/hooks/src/engine/
        # output_parser.rs). https://learn.chatgpt.com/docs/hooks
        return (
            frozenset({"systemMessage", "hookSpecificOutput"}),
            frozenset(HOOK_SCHEMAS["PermissionRequest"]["hso"]),
        )

    return (
        CODEX_COMMON_ROOT_FIELDS | {"decision", "reason", "hookSpecificOutput"},
        CODEX_CONTEXT_HSO_FIELDS,
    )


def _promote_permission_reason_to_context(hso: dict) -> None:
    """Move Claude/Gemini permission text to Codex model context."""
    permission_reason = hso.pop("permissionDecisionReason", "")
    if permission_reason and "additionalContext" not in hso:
        hso["additionalContext"] = permission_reason


def _normalize_codex_pretooluse_hso(
    hso: dict,
    *,
    root_decision: str,
    root_reason: str,
    system_message: str,
) -> dict:
    """Adapt portable PreToolUse HSO fields to Codex's stricter contract."""
    if hso.get("permissionDecision") == "ask":
        hso["permissionDecision"] = "deny"

    if "updatedInput" in hso:
        if root_decision == "block" or hso.get("permissionDecision") == "deny":
            hso.pop("updatedInput", None)
        else:
            hso["permissionDecision"] = "allow"
            hso.setdefault("permissionDecisionReason", "")
            return hso

    if hso.get("permissionDecision") == "deny":
        hso["permissionDecisionReason"] = hso.get("permissionDecisionReason") or root_reason or hso.get("additionalContext") or system_message or ""
        return hso

    hso.pop("permissionDecision", None)
    _promote_permission_reason_to_context(hso)
    return hso


def _drop_empty_codex_hso(filtered: dict, hso: dict, *, event: str) -> None:
    """Store HSO only when it carries more than the event name."""
    if "additionalContext" in hso and not hso["additionalContext"] and event != "PreToolUse":
        hso.pop("additionalContext", None)

    if len(hso) == 1 and "hookEventName" in hso:
        filtered.pop("hookSpecificOutput", None)
    elif hso:
        filtered["hookSpecificOutput"] = hso
    else:
        filtered.pop("hookSpecificOutput", None)


_CANONICAL_MESSAGE_FIELD_CANDIDATES: dict[str, tuple[str, ...]] = {
    # First non-empty candidate wins, per event. PreToolUse tries
    # additionalContext first (allow/warn case) then falls back to
    # permissionDecisionReason (deny case) — the two are mutually exclusive
    # by construction in _normalize_codex_pretooluse_hso(), never both
    # populated at once, so this is not an arbitrary preference order.
    "PreToolUse": ("hookSpecificOutput.additionalContext", "hookSpecificOutput.permissionDecisionReason"),
    "UserPromptSubmit": ("hookSpecificOutput.additionalContext",),
    "PostToolUse": ("hookSpecificOutput.additionalContext",),
    "SessionStart": ("hookSpecificOutput.additionalContext",),
}
_ALL_MESSAGE_FIELDS: dict[str, tuple[str, ...]] = {
    "PreToolUse": ("reason", "systemMessage", "hookSpecificOutput.additionalContext", "hookSpecificOutput.permissionDecisionReason"),
    "UserPromptSubmit": ("systemMessage", "hookSpecificOutput.additionalContext"),
    "PostToolUse": ("systemMessage", "hookSpecificOutput.additionalContext"),
    "SessionStart": ("systemMessage", "hookSpecificOutput.additionalContext"),
}
# No Stop/SubagentStop entry: Codex Stop responses only ever populate one
# field (stop_response_uses_only_decision_and_reason=True for Codex), so
# there is nothing to dedupe there. Claude/Gemini's Stop-event duplication
# is fixed separately, in response_to_reject_stop_and_continue() (platforms.py)
# — not here, since that fix applies to every cli_type's Stop response, not
# just Codex's.


def _get_field(filtered: dict, hso: dict, path: str) -> object:
    """Read a dotted "hookSpecificOutput.x" or plain root-field path."""
    if path.startswith("hookSpecificOutput."):
        return hso.get(path.split(".", 1)[1])
    return filtered.get(path)


def _clear_field(filtered: dict, hso: dict, path: str) -> None:
    """Clear a dotted "hookSpecificOutput.x" or plain root-field path."""
    if path.startswith("hookSpecificOutput."):
        hso.pop(path.split(".", 1)[1], None)
    else:
        filtered.pop(path, None)


def _dedupe_identical_message_fields(filtered: dict, hso: dict, *, event: str) -> None:
    """Clear any field whose text byte-matches the first-populated canonical
    candidate for this event. Runs for every decision (allow/deny/block) —
    whichever candidate is actually populated always keeps its message, so a
    blocking response is never left without a message. Codex's own TUI
    independently renders each populated response field as its own row with
    zero cross-field dedup, so autorun must never populate two fields with
    the same text for Codex. Claude/Gemini/Qwen/Agy are NOT touched here —
    their dual-field responses (e.g. reason + systemMessage) are intentional,
    pinned-test contracts for those clients, not the bug this function fixes.
    """
    canonical_path = canonical_value = None
    for path in _CANONICAL_MESSAGE_FIELD_CANDIDATES.get(event, ()):
        value = _get_field(filtered, hso, path)
        if value:
            canonical_path, canonical_value = path, value
            break
    if not canonical_path:
        return
    for path in _ALL_MESSAGE_FIELDS.get(event, ()):
        if path != canonical_path and _get_field(filtered, hso, path) == canonical_value:
            _clear_field(filtered, hso, path)


def validate_hook_response(event: str, response: dict, cli_type: str = "claude") -> dict:
    """
    Perform strict code-based enforcement of hook schemas.
    Filters the response dictionary to contain ONLY allowed fields for the target CLI.

    Args:
        event: Normalized event name (e.g. PreToolUse, Stop)
        response: Dictionary to validate and filter
        cli_type: Target CLI identifier from autorun.platforms

    Returns:
        Filtered dictionary containing only schema-compliant fields.
    """
    # Legacy Gemini CLI uses "BeforeTool" while autorun uses "PreToolUse".
    # Client calls may pass raw harness CLI names from payload['hook_event_name'],
    # while daemon-side calls pass normalized names. Handle both.
    event = to_autorun_event(event, cli_type)
    response = {k: v for k, v in response.items() if k != "_autorun_failure_code"}

    # Debug logging
    logger.debug(f"validate_hook_response(event={event}, cli_type={cli_type}) input decision={response.get('decision')}")

    # Platform.schema_type drives the validation branch (per platforms.py):
    #   "permissive" → Gemini-style decision/hookSpecificOutput inference
    #   "strict"     → Claude/Codex-style HOOK_SCHEMAS filter
    #   "none"       → ForgeCode-style template-only (no hook responses)
    from .platforms import get_platform

    platform = get_platform(cli_type)
    schema_type = platform.schema_type if platform else "strict"

    if schema_type == "none":
        return {}

    if platform:
        native = platform.hook_protocol.filter_response_to_harness_schema(event, response)
        if native is not None:
            return native

    if schema_type == "permissive":
        # Legacy Gemini CLI performs strict JSON schema validation.
        # Lifecycle events (SessionStart, AfterTool, etc.) MUST NOT have 'decision'.
        # We ensure it gets exactly what it expects per event.

        # Infer missing root decision/reason from hookSpecificOutput.
        if "hookSpecificOutput" in response:
            hso = response["hookSpecificOutput"]
            if "decision" not in response and "permissionDecision" in hso:
                d = hso["permissionDecision"]
                response["decision"] = "allow" if d == "allow" else "deny"
            if "reason" not in response and "permissionDecisionReason" in hso:
                response["reason"] = hso["permissionDecisionReason"]

        # Define Gemini lifecycle events (normalized)
        # These events generally do NOT support 'decision' or 'reason'.
        gemini_lifecycle_events = {"SessionStart", "SessionEnd", "PostToolUse", "BeforeModel", "AfterModel"}

        allowed_base = {"continue", "systemMessage", "stopReason", "suppressOutput"}

        # Determine if this is a lifecycle event or tool/agent event
        if event in gemini_lifecycle_events:
            # Lifecycle: strictly no decision/reason
            allowed = allowed_base | {"hookSpecificOutput"}
        else:
            # Tool/Agent/Stop: allows decision/reason
            allowed = allowed_base | {"decision", "reason", "hookSpecificOutput"}

        filtered = {k: v for k, v in response.items() if k in allowed}

        # Legacy Gemini CLI hookSpecificOutput filtering.
        if "hookSpecificOutput" in filtered:
            hso = filtered["hookSpecificOutput"]
            if event == "PreToolUse":
                # BeforeTool: tool_input + permission fields for portable test assertions
                # permissionDecision/permissionDecisionReason are the canonical portable
                # location per ctx.respond() docstring ("ALWAYS populated — use in tests")
                allowed_hso = {"hookEventName", "tool_input", "permissionDecision", "permissionDecisionReason"}
            elif event == "PermissionRequest":
                # Qwen Code reads hookSpecificOutput.decision, as Claude does.
                allowed_hso = HOOK_SCHEMAS["PermissionRequest"]["hso"]
            else:
                # Others (AfterTool, SessionStart, etc.): only allows additionalContext
                allowed_hso = {"hookEventName", "additionalContext"}
            filtered["hookSpecificOutput"] = {k: v for k, v in hso.items() if k in allowed_hso}

        return filtered

    if platform and platform.name == "codex":
        unsupported = set(platform.unsupported_response_fields_by_event.get(event, frozenset()))

        # Codex does not accept Claude's legacy allow marker. Keep only blocking
        # decisions, where the documented shape is decision="block" + reason.
        normalized = dict(response)
        if normalized.get("decision") in {"approve", "allow"}:
            normalized.pop("decision", None)
        elif normalized.get("decision") in {"deny", "ask"}:
            normalized["decision"] = platform.hook_protocol.root_block_decision

        if "decision" not in normalized:
            # Top-level reason is only part of Codex blocking responses. For
            # context injection, use systemMessage and/or additionalContext.
            normalized.pop("reason", None)
        elif normalized.get("decision") == platform.hook_protocol.root_block_decision:
            reason = normalized.get("reason") or normalized.get("systemMessage") or ""
            hso = normalized.get("hookSpecificOutput")
            hso_reason = hso.get("permissionDecisionReason", "") if isinstance(hso, dict) else ""
            normalized["reason"] = reason or hso_reason

        allowed, allowed_hso = _codex_hook_fields(event)
        allowed -= unsupported
        filtered = {k: v for k, v in normalized.items() if k in allowed}

        if "hookSpecificOutput" in filtered:
            hso = filtered["hookSpecificOutput"]
            if not isinstance(hso, dict):
                filtered.pop("hookSpecificOutput", None)
            else:
                hso_filtered = {k: v for k, v in hso.items() if k in allowed_hso}
                if event == "PreToolUse":
                    hso_filtered = _normalize_codex_pretooluse_hso(
                        hso_filtered,
                        root_decision=filtered.get("decision", ""),
                        root_reason=filtered.get("reason", ""),
                        system_message=filtered.get("systemMessage", ""),
                    )
                # Dedup runs for every event this Codex branch handles
                # (PreToolUse, UserPromptSubmit, PostToolUse — Stop/
                # SubagentStop have no _CANONICAL_MESSAGE_FIELD_CANDIDATES
                # entry, so this is a safe no-op for them).
                _dedupe_identical_message_fields(filtered, hso_filtered, event=event)
                _drop_empty_codex_hso(filtered, hso_filtered, event=event)

        return filtered

    # Strict validation for Claude Code (fails on unknown fields)
    schema = HOOK_SCHEMAS.get(event)
    if not schema:
        # Fallback for unknown events: allow universal common fields
        allowed_root = {"continue", "stopReason", "suppressOutput", "systemMessage"}
        return {k: v for k, v in response.items() if k in allowed_root}

    # 1. Filter root fields
    filtered = {k: v for k, v in response.items() if k in schema["root"]}

    # 2. Filter hookSpecificOutput if present and supported
    if "hookSpecificOutput" in filtered and schema["hso"]:
        hso = filtered["hookSpecificOutput"]
        allowed_hso = schema["hso"]
        filtered["hookSpecificOutput"] = {k: v for k, v in hso.items() if k in allowed_hso}
    elif "hookSpecificOutput" in filtered:
        # Event does not support hookSpecificOutput (e.g. Stop)
        del filtered["hookSpecificOutput"]

    return filtered


_DEFERRED_STOP_NOTICES = "deferred_stop_notices"
_DISPATCH_CACHE_KEY = object()
_DISPATCH_CACHE_MISSING = object()


class EventContext:
    """
    Rich context with MAGIC STATE PERSISTENCE.

    Any attribute access transparently reads/writes to persistent store via session_manager.py.
    ZERO boilerplate per field - just use ctx.file_policy = "SEARCH" and it persists!

    Usage:
        ctx.file_policy = "SEARCH"  # Saves automatically
        if ctx.autorun_active:      # Loads automatically
            ...
    """

    # Reserved attributes (not persisted)
    # Slot map (transcript-related fields clarified — they are NOT duplicates):
    #   _session_transcript : List[Dict]         — already-parsed recent messages (truncated ≤64KB at ingest).
    #                                               Used by pattern-search features needing the in-memory tail.
    #   _transcript         : LazyTranscript|None — lazily-built wrapper over _session_transcript
    #                                               that memoises string joins for regex searches.
    #                                               A cached view of _session_transcript, not fresh data.
    #   _transcript_path    : str|None            — absolute path to the JSONL on disk. Features that need
    #                                               fresh / long-tail reads (e.g. cache_guard's bounded
    #                                               reverse-scan) read the file themselves from this path.
    #                                               Distinct purpose from the two in-memory views above.
    __slots__ = (
        "_session_id",
        "_session_identity_authority",
        "_event",
        "_prompt",
        "_command_arguments",
        "_tool_name",
        "_tool_input",
        "_tool_input_envelopes",
        "_tool_result",
        "_session_transcript",
        "_state",
        "_transcript",
        "_store",
        "_cli_type",
        "_cli_type_explicit",
        "_cwd",
        "_deadline_monotonic",
        "_permission_mode",
        "_source",
        "_agent_id",
        "_agent_type",
        "_prompt_author",
        "_active_tools",
        "_host_task_list_tool",
        "_harness_entrypoint",
        "_agent_transcript_path",
        "_chain_notifications",
        "_transcript_path",
        "_last_response_usage",
        "_stop_hook_active",
        "_last_assistant_message",
        "_background_tasks",
        "_session_crons",
        "_fully_idle",
        "_server_url",
        "_harness_pid",
        "_harness_started_at_units",
    )

    # Stage constants for type consistency
    STAGE_INACTIVE = 0
    STAGE_1 = 1
    STAGE_2 = 2
    # Stage 2 complete, now counting down to Stage 3 (NOT a terminal state).
    # AI must pass stage3_countdown_calls more Stop cycles before Stage 3 instructions appear.
    STAGE_2_COMPLETED = 3  # Better name: STAGE_3_COUNTDOWN, kept for compatibility
    STAGE_3 = 4

    # Default values for magic state (used when key not in persistent store)
    _DEFAULTS = {
        "file_policy": "ALLOW",
        "session_status": "",
        "autorun_active": False,
        "autorun_stage": 0,
        "autorun_task": "",
        "autorun_mode": "standard",
        "activation_prompt": "",
        "session_blocked_patterns": [],
        "session_allowed_patterns": [],
        "recheck_count": 0,
        "hook_call_count": 0,
        "plan_active": False,
        "plan_type": "",
        "plan_arguments": "",  # v0.7: Store original user request from $ARGUMENTS
        "tool_calls_since_task_update": 0,  # v0.9: Counter for task staleness reminder
        "task_staleness_enabled": True,  # v0.9: Enable/disable reminder injection
        "task_staleness_threshold": None,  # v0.9: Session override (None = use CONFIG default)
        "task_staleness_initial_threshold": None,
        "task_staleness_subsequent_threshold": None,
        "task_staleness_agent_scope": None,
        "task_staleness_initial_checkpoint_complete": False,
        "task_staleness_last_threshold": 0,
        "task_staleness_reminder_count": 0,  # v0.10.2: Escalation level (1=normal, 2=stronger, 3+=enforce)
        "task_staleness_enforce_next": False,  # v0.10.2: One-shot PreToolUse deny flag
        "plan_awaiting_planning_tasks": False,  # v0.10: Nag until [PLANNING] tasks created
        "plan_awaiting_execution_tasks": False,  # v0.10: Nag until [TDD]/[EXEC] tasks created
        "plan_task_reminder_count": 0,  # v0.10.2: Escalation for remind_until_tasks_created
        "pending_stop_injection": None,  # v0.10: Stop-hook msg deferred to next PostToolUse
    }

    def __init__(
        self,
        session_id: str,
        event: str,
        prompt: str = "",
        tool_name: str = None,
        tool_input: Dict = None,
        tool_result: str = None,
        session_transcript: List = None,
        store: "ThreadSafeDB" = None,
        cli_type: str = None,
        cwd: str = None,
        deadline_monotonic: float | None = None,
        permission_mode: str = "default",
        source: str = "startup",
        agent_id: str | None = None,
        agent_type: str | None = None,
        prompt_author: str | None = None,
        active_tools: "frozenset[str] | None" = None,
        host_task_list_tool: str | None = None,
        transcript_path: str = None,
        agent_transcript_path: str = None,
        last_response_usage: "dict | None" = None,
        stop_hook_active: bool = False,
        last_assistant_message: str = "",
        background_tasks: List = None,
        session_crons: List = None,
        fully_idle: bool | None = None,
        session_identity_authority: SessionIdentityAuthority = "unresolved",
        server_url: str = "",
        harness_pid: Optional[int] = None,
        harness_started_at_units: Optional[int] = None,
        tool_input_envelopes: tuple[dict, ...] | None = None,
        harness_entrypoint: str | None = None,
    ):
        object.__setattr__(self, "_session_id", session_id)
        object.__setattr__(
            self,
            "_session_identity_authority",
            session_identity_authority,
        )
        object.__setattr__(self, "_event", event)
        object.__setattr__(self, "_prompt", prompt)
        object.__setattr__(self, "_command_arguments", "")
        object.__setattr__(self, "_tool_name", tool_name)
        object.__setattr__(self, "_tool_input", tool_input or {})
        object.__setattr__(self, "_tool_input_envelopes", tool_input_envelopes or (tool_input or {},))
        object.__setattr__(self, "_tool_result", tool_result)
        object.__setattr__(self, "_session_transcript", session_transcript or [])
        object.__setattr__(self, "_state", {})
        object.__setattr__(self, "_transcript", None)
        object.__setattr__(self, "_store", store)
        # Auto-detect CLI type from environment if not explicitly provided.
        # Keep an explicitness bit so shared-daemon task dispatch can avoid
        # treating an ambient fallback as a platform assertion.
        object.__setattr__(self, "_cli_type", cli_type)
        object.__setattr__(self, "_cli_type_explicit", cli_type is not None)
        # Working directory injected by client.py (_cwd field) for plan tracking
        object.__setattr__(self, "_cwd", cwd)
        try:
            deadline = float(deadline_monotonic)
        except (TypeError, ValueError):
            deadline = None
        if deadline is not None and (not math.isfinite(deadline) or deadline <= 0):
            deadline = None
        object.__setattr__(self, "_deadline_monotonic", deadline)
        # Permission mode from hook payload (plan/bypassPermissions/acceptEdits/default)
        object.__setattr__(self, "_permission_mode", permission_mode)
        # Path to the session's JSONL transcript (propagated from hook stdin).
        # Used by features that need to read raw usage / history (e.g. cache_guard).
        # Always present on hook-originated contexts; may be None for test / CLI contexts.
        object.__setattr__(self, "_transcript_path", transcript_path)
        object.__setattr__(self, "_last_response_usage", last_response_usage or None)
        object.__setattr__(self, "_server_url", server_url or "")
        # The process that launched this hook (hook payload "_pid": the harness,
        # or its launcher). None when the caller did not say.
        try:
            pid = int(harness_pid) if harness_pid is not None else None
        except (TypeError, ValueError):
            pid = None
        object.__setattr__(self, "_harness_pid", pid if pid and pid > 0 else None)
        try:
            started_at_units = (
                int(harness_started_at_units)
                if harness_started_at_units is not None
                else None
            )
        except (TypeError, ValueError):
            started_at_units = None
        object.__setattr__(
            self,
            "_harness_started_at_units",
            started_at_units if started_at_units and started_at_units > 0 else None,
        )
        # Session start source from hook payload (startup/resume/clear/compact)
        object.__setattr__(self, "_source", source)
        object.__setattr__(self, "_agent_id", agent_id or None)
        object.__setattr__(self, "_agent_type", agent_type or None)
        object.__setattr__(self, "_prompt_author", prompt_author or None)
        object.__setattr__(
            self,
            "_active_tools",
            None if active_tools is None else frozenset(active_tools),
        )
        object.__setattr__(self, "_host_task_list_tool", host_task_list_tool or None)
        object.__setattr__(self, "_harness_entrypoint", harness_entrypoint)
        object.__setattr__(self, "_agent_transcript_path", agent_transcript_path or None)
        object.__setattr__(self, "_stop_hook_active", bool(stop_hook_active))
        object.__setattr__(self, "_last_assistant_message", last_assistant_message or "")
        object.__setattr__(self, "_background_tasks", tuple(background_tasks or ()))
        object.__setattr__(self, "_session_crons", tuple(session_crons or ()))
        object.__setattr__(self, "_fully_idle", fully_idle if isinstance(fully_idle, bool) else None)
        object.__setattr__(self, "_chain_notifications", [])

    # === Read-only accessors for payload data ===
    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def session_identity_authority(self) -> SessionIdentityAuthority:
        return self._session_identity_authority

    @property
    def event(self) -> str:
        return self._event

    @property
    def cli_type(self) -> str:
        if self._cli_type is None:
            from .config import detect_cli_type

            detected = detect_cli_type()
            object.__setattr__(self, "_cli_type", detected)
        return self._cli_type

    @property
    def deadline_monotonic(self) -> float | None:
        """Absolute deadline shared by every stage of this hook request."""
        return self._deadline_monotonic

    @property
    def dispatch_cache(self) -> "dict | None":
        """Feature memos scoped to the current :meth:`AutorunApp.dispatch` call."""
        return object.__getattribute__(self, "_state").get(_DISPATCH_CACHE_KEY)

    @property
    def transcript_path(self) -> "str | None":
        """Absolute path to the session's JSONL transcript, if propagated.

        ``None`` when the EventContext was built outside a hook (e.g. unit
        tests, CLI subcommands) or when the hook payload did not include it.
        Features that need live token/cache info should read this and fall
        back to fail-open behaviour on ``None``.
        """
        return self._transcript_path

    @property
    def last_response_usage(self) -> "dict | None":
        """Usage of the session's latest model response, sent in the frame by a
        bridge that has no transcript file to name.

        OpenCode's plugin sends the newest assistant message's own fields, as
        its SDK's ``AssistantMessage`` type has them: ``providerID``,
        ``modelID``, ``tokens`` ({input, output, reasoning, cache: {read,
        write}}) and ``time`` ({created, completed}, epoch milliseconds).
        ``None`` when the frame carried none.
        """
        return self._last_response_usage

    @property
    def server_url(self) -> str:
        """Address the harness is listening on, when it told autorun one.

        OpenCode's plugin sends its `serverUrl` on attach; every other harness
        leaves this empty. Reading it through a real property rather than
        getattr keeps a broken plumbing path visible instead of silently None.
        """
        return self._server_url

    @property
    def harness_pid(self) -> Optional[int]:
        """The process that launched this hook (payload ``_pid``), or None.

        hook_entry.py sends its parent, the JS bridges their own pid; plan
        export uses it to tell a plan of a still-running session from one
        left behind.
        """
        return self._harness_pid

    @property
    def harness_started_at_units(self) -> Optional[int]:
        """Birth stamp paired with :attr:`harness_pid`, or None.

        The client captures both values from the same ``psutil.Process`` so a
        reused PID cannot impersonate the harness process that launched a
        delegation. Older hook payloads omit the stamp.
        """
        return self._harness_started_at_units

    @property
    def stop_hook_active(self) -> bool:
        """Whether Claude reports that this Stop hook is already continuing."""
        return self._stop_hook_active

    @property
    def last_assistant_message(self) -> str:
        """The current harness's structured final assistant message, if any."""
        return self._last_assistant_message

    @property
    def background_tasks(self) -> tuple:
        """Structured background tasks reported with the current Stop event."""
        return self._background_tasks

    @property
    def session_crons(self) -> tuple:
        """Structured session cron jobs reported with the current Stop event."""
        return self._session_crons

    @property
    def fully_idle(self) -> bool | None:
        """Whether the native Stop says all asynchronous work has ended."""
        return self._fully_idle

    @property
    def prompt(self) -> str:
        return self._prompt

    @property
    def command_arguments(self) -> str:
        """Argument tail from the matched command, excluding its spelling."""
        return self._command_arguments

    @property
    def tool_name(self) -> str:
        return self._tool_name

    @property
    def tool_input(self) -> Dict:
        return self._tool_input

    @property
    def tool_input_envelopes(self) -> tuple[dict, ...]:
        """Distinct native envelopes; command gates check each without merging."""
        return self._tool_input_envelopes

    @property
    def tool_result(self) -> str:
        return self._tool_result

    @property
    def tool_result_str(self) -> str:
        """tool_result coerced to str — safe for .lower(), re.search(), str ops.

        Claude Code sends tool_result as dict/list for Task/Plan tools (PostToolUse).
        Use this property everywhere text search is needed; use tool_result directly
        only when structured dict/list access is required (e.g. extracting task IDs).
        """
        return coerce_tool_result_to_str(self._tool_result)

    @property
    def cwd(self) -> Optional[str]:
        """Working directory injected by client.py via _cwd payload field.

        Used by plan_export.py:project_dir to scope plan tracking to the correct
        project. Returns None if not available (hooks fired without client injection).
        """
        return self._cwd

    @property
    def permission_mode(self) -> str:
        """Permission mode from hook payload (e.g. 'plan', 'bypassPermissions', 'acceptEdits', 'default').

        Used by plan_export.py:recover_unexported_plans to route plans to notes/ vs
        notes/rejected/ at SessionStart recovery time.
        """
        return self._permission_mode

    @property
    def source(self) -> str:
        """Session start source from hook payload: 'startup', 'resume', 'clear', or 'compact'.

        Claude Code sends this in SessionStart payloads to identify how the session was initiated.
        'clear' indicates Option 1 (clear context + bypass permissions) or /clear command.
        Used by plan_export.py:recover_unexported_plans as the primary Option 1 detection signal
        (permission_mode is 'default' at hook time due to a 2ms timing race — applied after hook).
        """
        return self._source

    @property
    def agent_id(self) -> "str | None":
        """Harness subagent identifier, absent on the primary agent."""
        return self._agent_id

    @property
    def agent_type(self) -> "str | None":
        """Harness agent type; not by itself proof that this is a subagent."""
        return self._agent_type

    @property
    def prompt_author(self) -> "str | None":
        """Who wrote the prompt, as the sender reported it; None when it did not.

        Only the in-process bridges send it. Read the author through
        ``resolve_prompt_author``, which also weighs ``agent_id`` and the
        harness's own prompt wrappers.
        """
        return self._prompt_author

    @property
    def active_tools(self) -> "frozenset[str] | None":
        """Effective model-facing tools, or None when the bridge cannot know."""
        return self._active_tools

    @property
    def host_task_list_tool(self) -> "str | None":
        """The task-list tool a host application keeps for this session.

        Set when the session runs inside a host that tracks work in its own
        tool in place of the harness's task tools (platforms.HostTaskList);
        None otherwise. The environment only says the host is there: whether
        this session has the tool is ``host_task_list_in_use``.
        """
        return self._host_task_list_tool

    @property
    def harness_entrypoint(self) -> str | None:
        """The entrypoint this hook forwarded, or None if unknown."""
        return self._harness_entrypoint

    #: Session state recording that a main session called its host's task-list
    #: tool (task_lifecycle.record_host_task_list_use). The environment
    #: variables that name the host do not prove the tool is attached (a desktop
    #: session without it was observed 2026-11-17), so only a call does.
    HOST_TASK_LIST_OBSERVED = "host_task_list_observed"

    @property
    def host_task_list_in_use(self) -> bool:
        """True once this main session called its host's task-list tool.

        Scoped like the task-call proof: a subagent's call proves nothing for
        the session, and a subagent never reads the main session's proof.
        """
        if not self._host_task_list_tool or self.agent_id:
            return False
        return bool(self.state_get(self.HOST_TASK_LIST_OBSERVED, False))

    #: Session state recording that a main session called one of its task
    #: tools successfully (task_lifecycle.track_task_operations): the model
    #: that made the call, or True where the transcript names none.
    TASK_TOOLS_OBSERVED = "task_tools_observed"

    def current_model(self) -> "str | None":
        """The model behind this session's newest transcript answer, if named."""
        from .transcript_commands import latest_assistant_model

        return latest_assistant_model(self.transcript_path)

    @property
    def task_tool_evidence(self) -> "frozenset[str] | None":
        """What task gates may assume about this session's task tools.

        The one answer every capability check reads. A reported list, or one a
        harness switch proved, comes first (``active_tools``). Otherwise, where
        the registry allows it, a task call this main session already made
        successfully proves the tools: a Claude session on an older model has
        them without any switch. None means unknown.

        A host that keeps its own task list answers first, with an empty set,
        once this session has called that list's tool (``host_task_list_in_use``):
        the host told the model not to use the harness's task tools, so no task
        gate may demand them, whatever a switch or an earlier task call would
        otherwise prove. Before such a call the host variables prove nothing and
        the session is judged as a terminal session with the same switches.
        """
        if self.host_task_list_in_use:
            return frozenset()
        if self._active_tools is not None:
            return self._active_tools
        from .platforms import platform_for, registered_task_tools

        if self.agent_id or not platform_for(self.cli_type).task_evidence_from_task_calls:
            return None
        observed = self.state_get(self.TASK_TOOLS_OBSERVED, False)
        if not observed:
            return None
        if isinstance(observed, str):
            # A task call proves the tools for the model that made it. After a
            # `/model` switch to one Claude Code offers no task tools, holding
            # the old proof kept Stop demanding task updates the agent could
            # not make; the answer is unknown again until this model calls one.
            current = self.current_model()
            if current is not None and current != observed:
                return None
        return registered_task_tools(self.cli_type)

    @property
    def agent_transcript_path(self) -> "str | None":
        """Child-agent transcript path when the harness reports one separately."""
        return self._agent_transcript_path

    def state_get_stored(self, name: str, default=None, *, session_id: str | None = None):
        """Read a session-scoped field from storage, bypassing the daemon cache.

        For the few fields another process may change while this daemon
        runs (see ThreadSafeDB.get_stored). Other stores read normally.
        """
        store = object.__getattribute__(self, "_store")
        target_session = session_id or object.__getattribute__(self, "_session_id")
        if isinstance(store, ThreadSafeDB):
            try:
                return store.get_stored(f"{target_session}:{name}", default)
            except SessionStateError as exc:
                self._raise_tool_gate_read_failure(exc)
                raise
        return self.state_get(name, default, session_id=session_id)

    def _raise_tool_gate_read_failure(self, exc: SessionStateError) -> None:
        """An unreadable guard input cannot become an absent policy."""
        from .client import is_tool_gate_event

        if is_tool_gate_event(self.event):
            cache = self.dispatch_cache
            if cache is not None:
                # Retain evidence even if a legacy guard catches the exception.
                cache["state_read_failure"] = exc
            raise exc

    def state_get(self, name: str, default=None, *, session_id: str | None = None):
        """Read a session-scoped field through the shared daemon cache.

        Tool gates propagate read failures rather than inventing an absent policy.
        Other events report contention and return ``default``. A read that lost
        the race never began, so the honest answer is the one every caller
        already handles: the value it gets when the field is absent. Raising
        instead took whole hooks down with it. Eight spawned processes crossed
        one reminder boundary on Windows and the one that lost the lock exited
        1; inside the daemon the same raise came out of a task-snapshot read
        and replaced an entire ``PostToolUse`` response, so the Pi receipt it
        was carrying arrived with no ``_autorun_bridge`` key at all.

        Corruption is not contention and still raises. A state file that will
        not parse has no safe default, and answering ``default`` there would
        invent state rather than report that it cannot be read.
        """
        store = object.__getattribute__(self, "_store")
        target_session = session_id or object.__getattribute__(self, "_session_id")
        try:
            if store:
                if isinstance(store, ThreadSafeDB):
                    return store.get(
                        f"{target_session}:{name}",
                        default,
                        timeout=state_lock_timeout(self, floor=store._state_timeout),
                    )
                return store.get(f"{target_session}:{name}", default)
            with session_state(target_session, timeout=state_lock_timeout(self)) as state:
                return state.get(name, default)
        except SessionStateError as exc:
            self._raise_tool_gate_read_failure(exc)
            if not state_failure_is_contention(exc):
                raise
            report_state_persistence_failure(self, [name], target_session, exc)
            return default

    def state_set(self, name: str, value, *, session_id: str | None = None) -> StateWriteOutcome:
        """Persist a scoped field and update this request's local cache."""
        store = object.__getattribute__(self, "_store")
        own_session = object.__getattribute__(self, "_session_id")
        target_session = session_id or own_session
        if store:
            try:
                if isinstance(store, ThreadSafeDB):
                    status = store.set(
                        f"{target_session}:{name}",
                        value,
                        timeout=state_lock_timeout(self, floor=store._state_timeout),
                    )
                else:
                    status = store.set(f"{target_session}:{name}", value)
            except SessionPersistenceError as exc:
                # Reported rather than raised: a hook that fails here would
                # block a tool call over bookkeeping. The value is already
                # gone from the shared cache; drop it from this request too so
                # the rest of the dispatch cannot decide from state that does
                # not exist.
                report_state_persistence_failure(self, [name], target_session, exc)
                if target_session == own_session:
                    object.__getattribute__(self, "_state").pop(name, None)
                return StateWriteOutcome(StateWriteStatus.FAILED, exc)
            if not isinstance(status, StateWriteStatus):
                # Compatibility for lightweight stores used by integrations;
                # returning normally still means their synchronous set landed.
                status = StateWriteStatus.DURABLE
        else:
            persisted = copy.deepcopy(value) if isinstance(value, (list, dict, set)) else value
            try:
                with session_state(target_session, timeout=state_lock_timeout(self)) as state:
                    state[name] = persisted
            except SessionStateError as exc:
                report_state_persistence_failure(self, [name], target_session, exc)
                if target_session == own_session:
                    object.__getattribute__(self, "_state").pop(name, None)
                return StateWriteOutcome(StateWriteStatus.FAILED, exc)
            status = StateWriteStatus.DURABLE
        if target_session == own_session:
            state = object.__getattribute__(self, "_state")
            state[name] = copy.deepcopy(value) if isinstance(value, (list, dict)) else value
        return StateWriteOutcome(status)

    def state_update(
        self,
        name: str,
        updater: Callable[[Any], Any],
        default=None,
        *,
        session_id: str | None = None,
    ):
        """Atomically update a scoped field across concurrent hook processes."""
        store = object.__getattribute__(self, "_store")
        own_session = object.__getattribute__(self, "_session_id")
        target_session = session_id or own_session
        try:
            if store:
                if isinstance(store, ThreadSafeDB):
                    value = store.update(
                        f"{target_session}:{name}",
                        updater,
                        default,
                        timeout=state_lock_timeout(self, floor=store._state_timeout),
                    )
                else:
                    value = store.update(f"{target_session}:{name}", updater, default)
            else:
                with session_state(target_session, timeout=state_lock_timeout(self)) as state:
                    current = state.get(name, default)
                    if isinstance(current, (list, dict, set)):
                        current = copy.deepcopy(current)
                    value = updater(current)
                    state[name] = copy.deepcopy(value) if isinstance(value, (list, dict, set)) else value
        except SessionStateError as exc:
            if isinstance(exc, SessionPersistenceError):
                error = exc
            elif isinstance(exc, SessionTimeoutError):
                error = SessionPersistenceError(
                    f"State update never ran for {target_session} ({name}): {exc}"
                )
            else:
                error = SessionPersistenceError(f"State update was not saved for {target_session} ({name}): {exc}")
            # Chain before reporting, not only at the raise below: the reporter
            # reads __cause__ to tell a lock timeout apart from lost data, and
            # `raise ... from exc` would set it too late to be seen. Only a new
            # wrapper is chained: ThreadSafeDB.update already chained its
            # SessionTimeoutError, and overwriting that with the error itself
            # reported contention as data loss and skipped its retry.
            if error is not exc:
                error.__cause__ = exc
            report_state_persistence_failure(self, [name], target_session, error)
            self._raise_tool_gate_read_failure(error)
            if error is exc:
                raise
            raise error from exc
        if target_session == own_session:
            state = object.__getattribute__(self, "_state")
            state[name] = copy.deepcopy(value) if isinstance(value, (list, dict)) else value
        return value

    def queue_deferred_stop_notice(self, message: str) -> None:
        """Append an allowed-Stop notice or tool-result text for a later native injection event."""
        self.state_update(
            _DEFERRED_STOP_NOTICES,
            lambda queued: [*(queued if isinstance(queued, list) else []), message][-32:],
            [],
        )

    def pop_deferred_stop_notice(self) -> str | None:
        """Atomically consume the queued notices as one text, so concurrent hooks
        cannot repeat them and an old one cannot hold back a newer one."""
        queued = self.state_get_stored(_DEFERRED_STOP_NOTICES, [])
        if not isinstance(queued, list) or not queued:
            return None
        consumed: list[str] = []

        def take_all(queued):
            consumed[:] = [str(value) for value in queued] if isinstance(queued, list) else []
            return []

        self.state_update(_DEFERRED_STOP_NOTICES, take_all, [])
        return "\n\n".join(consumed) or None

    def state_set_volatile(self, name: str, value, *, session_id: str | None = None) -> None:
        """Set daemon-lifetime advisory state, with durable direct-mode fallback."""
        store = object.__getattribute__(self, "_store")
        own_session = object.__getattribute__(self, "_session_id")
        target_session = session_id or own_session
        if store:
            store.set_volatile(f"{target_session}:{name}", value)
        else:
            self.state_set(name, value, session_id=target_session)
        if target_session == own_session:
            state = object.__getattribute__(self, "_state")
            state[name] = copy.deepcopy(value) if isinstance(value, (list, dict)) else value

    @property
    def uses_volatile_store(self) -> bool:
        """Whether advisory updates land in daemon memory rather than on disk.

        ``state_update_volatile`` writes to the daemon's ThreadSafeDB when one
        is attached and falls back to durable state when it is not. A caller
        that adds a durable checkpoint *because* volatile state dies with the
        daemon has to know which of the two happened: without a store the
        advisory write is already durable, and repeating it is not free -- a
        blind set of a field other processes are incrementing loses their work.
        """
        store = object.__getattribute__(self, "_store")
        return store is not None and not getattr(store, "_persist_volatile_state", False)

    def state_update_volatile(
        self,
        name: str,
        updater: Callable[[Any], Any],
        default=None,
        *,
        session_id: str | None = None,
    ):
        """Atomically update daemon-lifetime advisory state."""
        store = object.__getattribute__(self, "_store")
        own_session = object.__getattribute__(self, "_session_id")
        target_session = session_id or own_session
        if store:
            value = store.update_volatile(f"{target_session}:{name}", updater, default)
        else:
            value = self.state_update(name, updater, default, session_id=target_session)
        if target_session == own_session:
            state = object.__getattribute__(self, "_state")
            state[name] = copy.deepcopy(value) if isinstance(value, (list, dict)) else value
        return value

    @contextlib.contextmanager
    def state_synchronized(self, *, session_id: str | None = None):
        """Scope a direct persistence block so daemon threads take turns.

        The context-manager form for callers whose persistence is already a
        ``with`` block and cannot be inverted into a callable. Outside the
        daemon there is no shared cache to serialize against, so this is a
        no-op and the file lock alone orders concurrent processes.
        """
        store = object.__getattribute__(self, "_store")
        target_session = session_id or object.__getattribute__(self, "_session_id")
        if not store:
            yield
            return
        with store.synchronized_session(target_session):
            yield

    def state_synchronize(
        self,
        operation: Callable[[], Any],
        *,
        session_id: str | None = None,
    ) -> Any:
        """Run a direct persistence operation without exposing stale daemon state."""
        with self.state_synchronized(session_id=session_id):
            return operation()

    # === MAGIC STATE: __getattr__ / __setattr__ ===
    def __getattr__(self, name: str):
        """
        Magic getter - reads from persistent store automatically.

        ctx.file_policy  ->  store[session_id:file_policy] or default

        ATOMICITY WARNING: __getattr__ and __setattr__ are NOT atomic for
        read-modify-write. ``ctx.counter = ctx.counter + 1`` does separate
        ThreadSafeDB.get() then ThreadSafeDB.set() — the RLock is released
        between calls, so concurrent threads can interleave and lose updates.

        Concurrency scenarios (single daemon serves all CLIs):
        - Multiple Claude Code sessions in same directory: CONCURRENT
        - Multiple Gemini CLI sessions in same directory: CONCURRENT
        - Mixed Claude + Gemini sessions: CONCURRENT
        - Same session, rapid hooks dispatched to thread pool: CONCURRENT

        What is safe despite non-atomic read-modify-write:
        - Different sessions have different session_id keys, so session-scoped
          state (ctx.file_policy, ctx.autorun_stage) cannot collide across
          sessions even under concurrent access.
        - Global scope (__global__ key): security-sensitive code uses
          state_update() for atomic read-modify-write.

        What is at risk:
        - PostToolUse counters (ctx.tool_calls_since_task_update) could lose
          increments if two PostToolUse hooks from the same session execute
          simultaneously in the thread pool. Impact is low: staleness reminder
          delayed by one cycle, no data corruption or security bypass.
        - Stop counters (ctx.hook_call_count, ctx.recheck_count) are safe
          because Stop events are inherently serial per session — the CLI
          must wait for the hook response before deciding to stop or continue,
          so two Stop hooks from the same session cannot race.

        Rule for new handlers:
        - Session-scoped simple writes (ctx.x = value): safe, last-writer-wins
        - Session-scoped read-modify-write (ctx.x = ctx.x + 1): acceptable
          for advisory counters in PostToolUse; safe in Stop (serial per session)
        - Security-critical counters: MUST NOT use ctx magic attributes.
          Use session_state() context manager for atomic read-modify-write
        - Global-scoped read-modify-write: MUST use state_update()
        """
        # Check local cache first (for this request)
        state = object.__getattribute__(self, "_state")
        if name in state:
            return state[name]

        # Load from persistent store
        store = object.__getattribute__(self, "_store")
        session_id = object.__getattribute__(self, "_session_id")
        if store:
            key = f"{session_id}:{name}"
            try:
                value = store.get(key)
            except SessionStateError as exc:
                self._raise_tool_gate_read_failure(exc)
                raise
            if value is not None:
                state[name] = value
                return value

        # Return default
        defaults = object.__getattribute__(self, "_DEFAULTS")
        return defaults.get(name)

    def __setattr__(self, name: str, value):
        """
        Magic setter - writes to persistent store automatically.

        ctx.file_policy = "SEARCH"  ->  store[session_id:file_policy] = "SEARCH"

        Handles list/dict with deep copy for clean serialization.
        """
        # Deep copy lists/dicts to ensure clean serialization
        if isinstance(value, (list, dict)):
            value = copy.deepcopy(value)

        # Update local cache
        state = object.__getattribute__(self, "_state")
        state[name] = value

        # Persist to store
        store = object.__getattribute__(self, "_store")
        session_id = object.__getattribute__(self, "_session_id")
        if store:
            key = f"{session_id}:{name}"
            if isinstance(store, ThreadSafeDB):
                # The request's deadline sets the lock budget, as in
                # state_set; the store's own floor gave up after 0.5 s with
                # seconds of the handler's allowance unspent.
                store.set(key, value, timeout=state_lock_timeout(self, floor=store._state_timeout))
            else:
                store.set(key, value)

    # === Computed Properties (not persisted) ===
    @property
    def transcript(self) -> LazyTranscript:
        t = object.__getattribute__(self, "_transcript")
        if t is None:
            t = LazyTranscript(self._session_transcript)
            object.__setattr__(self, "_transcript", t)
        return t

    @property
    def file_exists(self) -> bool:
        file_path = self._tool_input.get("file_path", "")
        if not file_path:
            return False
        try:
            return Path(file_path).resolve().exists()
        except (OSError, ValueError):
            return False

    @staticmethod
    def _resolve_channel(param: Union[bool, str], default_text: str) -> Optional[str]:
        """Resolve a to_human/to_ai channel parameter to message text or None.

        Args:
            param: True → use default_text, False → skip channel, str → use as message
            default_text: The reason text to use when param is True
        Returns:
            Message text for the channel, or None to skip it.
        """
        if param is True:
            return default_text
        if isinstance(param, str) and param:
            return param
        return None  # False, empty string, or unsupported type → skip

    def add_chain_notification(self, message: str, channel: str = "human"):
        """Accumulate a notification for the eventual chain response.

        Handlers that need to notify (export confirmations, audit records, etc.)
        without blocking the chain should call this and return None.
        Accumulated notifications are auto-merged into the next respond() call.

        Args:
            message: Notification text
            channel: "human" (systemMessage), "ai" (additionalContext), or "both"
        """
        # Interoperability Superset: remap tool placeholders for the target CLI
        formatted = format_suggestion(message, self.cli_type)
        self._chain_notifications.append((formatted, channel))

    # === UNIFIED RESPONSE BUILDER (DRY: single method handles all events) ===
    def respond(self, decision: str = "allow", reason: str = "", *, to_human: Union[bool, str] = True, to_ai: Union[bool, str] = True) -> dict:
        """
        Unified response builder - automatically formats for event type.

        Returns a response compatible with BOTH Claude Code and Gemini CLI:
        - Claude Code reads: hookSpecificOutput.permissionDecision
        - Gemini CLI reads: top-level decision field

        Ensures both CLIs are first-class citizens by mapping decisions
        to their respective capabilities (e.g., 'ask' for Claude, 'deny' for Gemini).

        Args:
            decision: One of "allow", "deny", "ask", "block"
            reason: Message to include in response
            to_human: Controls systemMessage (user terminal). Only meaningful for PATHWAY 2
                (PostToolUse and UserPromptSubmit events):
                  True (default) — systemMessage = reason
                  False          — no systemMessage
                  "custom msg"   — systemMessage = custom string
            to_ai: Controls hookSpecificOutput.additionalContext (Claude AI context).
                Only meaningful for PATHWAY 2:
                  True (default) — additionalContext = reason
                  False          — no hookSpecificOutput
                  "custom msg"   — additionalContext = custom string
                All other pathways (PreToolUse, Stop, SessionStart, etc.) silently ignore
                to_human/to_ai to preserve their existing semantics and safety invariants.

        Returns:
            dict: Hook response compatible with Claude Code and Gemini CLI

        Usage:
            return ctx.respond("allow")
            return ctx.respond("deny", "File creation blocked")
            return ctx.respond("block", injection_prompt)  # For Stop events

        Exit Code Semantics (CORRECTED):
        --------------------------------
        Exit code 0 = hook succeeded (even when denying tool access)
        Exit code 2 = blocking ERROR causing "hook error" in UI (Claude Code only)
        JSON permissionDecision: "deny" blocks the tool
        JSON systemMessage shows suggestion
        JSON continue: true lets AI continue

        References:
        - GitHub Issues: https://github.com/anthropics/claude-code/issues/4669, https://github.com/anthropics/claude-code/issues/18312,
          https://github.com/anthropics/claude-code/issues/13744, https://github.com/anthropics/claude-code/issues/20946, https://github.com/anthropics/claude-code/issues/10964
        - Hook docs: https://code.claude.com/docs/en/hooks
        - plugins/autorun/AGENTS.md: "Hook error prevention" section
        """
        cli_type = self.cli_type
        from .platforms import get_platform

        platform = get_platform(cli_type)
        protocol = platform.hook_protocol if platform else _PLATFORMS["claude"].hook_protocol
        logger.debug(f"respond: event={self._event} decision={decision} to_human={to_human!r} to_ai={to_ai!r} cli_type={cli_type}")

        # Use the raw reason - final json.dumps() in the daemon/client will handle escaping.
        # Interoperability Superset: remap tool placeholders for the target CLI.
        msg_reason = format_suggestion(reason or "", cli_type)

        # =====================================================================
        # PATHWAY 1: PreToolUse (Permission Decisions)
        # =====================================================================
        if self._event == "PreToolUse":
            # PATHWAY 1: to_human/to_ai silently ignored — hookSpecificOutput always kept for security.
            if to_human is not True or to_ai is not True:
                logger.debug("respond: to_human/to_ai ignored for PreToolUse — hookSpecificOutput always kept")
            resp = protocol.pretool_response(
                decision,
                msg_reason,
                get_cli_event_name(self._event, cli_type),
            )
            return validate_hook_response(self._event, resp, cli_type=cli_type)

        # =====================================================================
        # PATHWAY 2: UserPromptSubmit & PostToolUse (Context Injection)
        # =====================================================================
        if self._event in ("UserPromptSubmit", "PostToolUse"):
            resp = protocol.block_decision_for_context_event(self._event, msg_reason) if decision != "allow" else None
            if resp is not None:
                return validate_hook_response(self._event, resp, cli_type=cli_type)

            human_text = self._resolve_channel(to_human, msg_reason)
            ai_text = self._resolve_channel(to_ai, msg_reason)

            # Merge accumulated chain notifications
            # ai_echo_only tracks whether the AI text is made up solely of
            # already-shown content, so the systemMessage fallback below does
            # not reprint it to the user.
            ai_echo_only = False
            if self._chain_notifications:
                human_channels = _bug_18534_human_channels(cli_type)  # BUG #18534: WHEN FIXED, REPLACE WITH: human_channels = {"human", "both"}
                human_notifs = [m for m, c in self._chain_notifications if c in human_channels]
                ai_notifs = [m for m, c in self._chain_notifications if c in ("ai", "both", AI_ECHO_CHANNEL)]
                echo_notifs = [m for m, c in self._chain_notifications if c == AI_ECHO_CHANNEL]
                # Suppress the human fallback whenever the only content that would
                # reach it is already-shown text. Keyed on the human side being
                # empty, not on echo being the sole notification: another handler
                # queueing an unrelated message must not re-expose the echo.
                ai_echo_only = bool(echo_notifs) and not human_notifs and not ai_text
                if human_notifs:
                    prefix = "\n".join(human_notifs)
                    human_text = f"{prefix}\n{human_text}" if human_text else prefix
                if ai_notifs:
                    prefix = "\n".join(ai_notifs)
                    ai_text = f"{prefix}\n{ai_text}" if ai_text else prefix
                self._chain_notifications.clear()

            # A harness whose tool-result hook cannot add text gets it before
            # its next model call instead (deliver_deferred_stop_notice).
            if (
                self._event == "PostToolUse"
                and ai_text
                and platform
                and "BeforeModel" in platform.deferred_stop_notice_events
            ):
                try:
                    self.queue_deferred_stop_notice(ai_text)
                except Exception as exc:  # noqa: BLE001 - the tool already ran; only its notice is lost
                    logger.error("autorun could not queue text for the next model call: %s", exc)

            # systemMessage: prefer human_text, fall back to ai_text for backwards compat.
            # reason="": prevents double-print when systemMessage is set
            #   (claude-code-hooks-api.md:202-210).
            # NOTE: reason="" keyed on human_text (not sys_msg) to preserve backwards compat:
            #   to_human=False → human_text=None → reason=msg_reason (old AI-injection path kept)
            # The fallback is skipped when ai_text is purely echoed content: the
            # user has already seen it, and repeating it is the duplicate this
            # channel exists to prevent.
            sys_msg = human_text or ("" if ai_echo_only else ai_text) or ""
            resp = protocol.context_response(
                event_name=get_cli_event_name(self._event, cli_type),
                system_message=sys_msg,
                root_reason="" if human_text else msg_reason,
                additional_context=ai_text,
            )

            return validate_hook_response(self._event, resp, cli_type=cli_type)

        # =====================================================================
        # PATHWAY 2b: PreCompact (Compaction Hold)
        # =====================================================================
        # A successful PreCompact hook's stdout is added to the compaction
        # instructions, so an allow writes nothing. A block is decision/reason
        # alone: Claude Code shows the reason and discards continue and
        # systemMessage on this event.
        # https://code.claude.com/docs/en/hooks#precompact
        if self._event == "PreCompact":
            resp = protocol.block_decision_for_context_event(self._event, msg_reason) if decision != "allow" else None
            return {} if resp is None else validate_hook_response(self._event, resp, cli_type=cli_type)

        # =====================================================================
        # PATHWAY 3: Stop & SubagentStop (Stop Prevention)
        # =====================================================================
        if self._event in ("Stop", "SubagentStop"):
            # PATHWAY 3: to_human/to_ai silently ignored — systemMessage already human+AI visible.
            if to_human is not True or to_ai is not True:
                logger.debug(f"respond: to_human/to_ai ignored for {self._event} — systemMessage already human-visible")

            # Merge accumulated chain notifications (Interoperability Superset)
            stop_msg = msg_reason
            if self._chain_notifications:
                # For Stop, we merge everything into the main message since
                # Claude doesn't support additionalContext here.
                # AI_ECHO_CHANNEL is already-shown text: deliverable to the AI,
                # never re-printed to the user on any pathway.
                notifs = [m for m, c in self._chain_notifications if c != AI_ECHO_CHANNEL]
                prefix = "\n".join(notifs)
                stop_msg = f"{prefix}\n{stop_msg}" if stop_msg else prefix
                self._chain_notifications.clear()

            # Claude Code Stop Schema:
            # - MUST NOT contain 'decision' or 'reason' for standard allow
            # - ONLY supports 'continue', 'stopReason', 'suppressOutput', 'systemMessage'
            if decision == "block":
                resp = protocol.response_to_reject_stop_and_continue(stop_msg)
                return validate_hook_response(self._event, resp, cli_type=cli_type)

            if platform and platform.deferred_stop_notice_events and stop_msg:
                try:
                    self.queue_deferred_stop_notice(stop_msg)
                except Exception as exc:  # noqa: BLE001 - an advisory notice cannot reverse allow
                    logger.error(
                        "autorun could not queue an allowed Stop notice for the next %s "
                        "injection point; allowing Stop without the notice: %s",
                        platform.display_name,
                        exc,
                    )
                stop_msg = ""

            resp = {
                "continue": True,
                "stopReason": "",
                "suppressOutput": False,
                "systemMessage": stop_msg,
            }
            return validate_hook_response(self._event, resp, cli_type=cli_type)

        # =====================================================================
        # PATHWAY 4: SessionStart (Startup Injections)
        # =====================================================================
        if self._event == "SessionStart":
            # systemMessage reaches the user only and additionalContext the model
            # only, on Claude Code, Codex, Gemini CLI and Qwen alike. The reason
            # is for both; to_human/to_ai are not supported here.
            # https://code.claude.com/docs/en/hooks#sessionstart-decision-control
            human_notifs = [m for m, c in self._chain_notifications if c in ("human", "both")]
            ai_notifs = [m for m, c in self._chain_notifications if c in ("ai", "both", AI_ECHO_CHANNEL)]
            self._chain_notifications.clear()
            ai_text = "\n".join(filter(None, [*ai_notifs, msg_reason]))
            resp = {
                "continue": True,
                "stopReason": "",
                "suppressOutput": False,
                "systemMessage": "\n".join(filter(None, [*human_notifs, msg_reason])),
            }
            if ai_text:
                resp["hookSpecificOutput"] = {"hookEventName": "SessionStart", "additionalContext": ai_text}

            return validate_hook_response(self._event, resp, cli_type=cli_type)

        # =====================================================================
        # FALLBACK: Universal Default
        # =====================================================================
        final_response = {
            "continue": True,
            "stopReason": "",
            "suppressOutput": False,
            "systemMessage": msg_reason,
        }

        # Enforce strict schema validation before returning
        return validate_hook_response(self._event, final_response, cli_type=cli_type)

    def command_response(self, response_text: str, continue_loop: bool = True, *, ai_text: str | None = None) -> Dict:
        """
        Response for locally-handled commands (UserPromptSubmit).

        Sends response_text to BOTH user (systemMessage) and AI (additionalContext).
        This ensures command output like /ar:tasks status is visible to the AI,
        not just displayed in the user's terminal.

        Args:
            response_text: The command output message
            continue_loop: True (default) keeps AI running. False for estop/stop.
            ai_text: The AI's context instead of response_text (CommandReply).

        Usage:
            return ctx.command_response("✅ AutoFile policy: strict-search")
            return ctx.command_response("Emergency stop!", continue_loop=False)
        """
        # Notices queued by the prompt chain before the command ran (a task's
        # wait on the user ending, for one) go out with the command's reply.
        notices = "\n".join(message for message, channel in self._chain_notifications if channel != AI_ECHO_CHANNEL)
        self._chain_notifications.clear()
        if notices:
            response_text = f"{notices}\n{response_text}" if response_text else notices
        resp = {
            "continue": continue_loop,
            "stopReason": "",
            "suppressOutput": False,
            "systemMessage": response_text,
            "hookSpecificOutput": {
                "hookEventName": get_cli_event_name(self._event, self.cli_type),
                "additionalContext": response_text if ai_text is None else ai_text,
            },
        }
        return validate_hook_response(self._event, resp, cli_type=self.cli_type)

    # === Convenience aliases ===
    def allow(self, reason: str = "") -> Dict:
        return self.respond("allow", reason)

    def notice(self, reason: str = "") -> Dict:
        """Let the action go on, with a message, without approving it.

        ``allow`` on PreToolUse also skips Claude Code's own permission prompt,
        so it is for calls the user granted; warnings use this.
        """
        if self._event != "PreToolUse":
            return self.respond("allow", reason)
        from .platforms import platform_for

        resp = platform_for(self.cli_type).hook_protocol.pretool_notice(
            format_suggestion(reason, self.cli_type), get_cli_event_name(self._event, self.cli_type))
        return validate_hook_response(self._event, resp, cli_type=self.cli_type)

    def deny(self, reason: str) -> Dict:
        return self.respond("deny", reason)

    def ask(self, reason: str) -> Dict:
        return self.respond("ask", reason)

    def continue_running(self, reason: str) -> Dict:
        """Continue running the AI session (sends "block" to the Stop hook).

        For Stop/SubagentStop events only. Under the hood this sends the
        protocol action "block" which tells Claude Code / Gemini CLI
        "do not end the session, the AI should keep working."

        The AI sees `reason` as the stop-hook message (e.g. incomplete tasks).
        Does NOT override PreToolUse deny — tool-level decisions and
        session-level continue are independent (separate handler chains).
        """
        return self.respond("block", reason)

    # ctx.block(reason) is the old name — "block" matches the protocol action
    # sent in the Stop hook response JSON, but the name was confusing because
    # it sounds like blocking the AI when it actually keeps the AI running.
    # Kept as alias because test_core.py tests the convenience method API
    # (allow/deny/ask/block) and external code may use ctx.block().
    block = continue_running


@dataclass(frozen=True)
class CommandReply:
    """A command handler's reply when the AI should get other text than the user.

    ``shown`` is printed to the user; ``for_ai`` is the AI's context for the
    turn the command's prompt starts. A handler that returns a plain string
    sends the same text to both.
    """

    shown: str
    for_ai: str


# === WHO WROTE A PROMPT ===
PROMPT_AUTHORS = ("user", "subagent", "model", "automation", "harness")


def resolve_prompt_author(ctx: EventContext) -> str:
    """Who wrote ``ctx.prompt``: the one place autorun decides it.

    - ``subagent``: ``ctx.agent_id`` is set (Claude Code and Codex send it only
      for hooks fired inside a subagent). Checked first, so no frame field can
      turn a subagent's turn into the user's.
    - ``model`` or ``automation``: the bridge's ``prompt_author`` frame field
      (OpenCode's model-callable tool; Pi's ``rpc`` and ``extension`` input
      sources). A value autorun does not know counts as ``automation``.
    - ``harness``: the prompt starts with one of the platform's
      ``harness_authored_prompt_prefixes``.
    - ``user``: otherwise. A typed prompt on a hook harness carries no
      ``prompt_author`` field at all, so an absent field is the user's.
    """
    if ctx.agent_id:
        return "subagent"
    reported = ctx.prompt_author
    if reported and reported != "user":
        return reported if reported in PROMPT_AUTHORS else "automation"
    if (ctx.prompt or "").lstrip().startswith(platform_for(ctx.cli_type).harness_authored_prompt_prefixes):
        return "harness"
    return "user"


# === WHICH CONVERSATION AN EVENT BELONGS TO ===
# Session state recording that this session was forked from another; its
# value is the source that said so. Written once, never cleared.
CONVERSATION_FORKED_FROM = "conversation_forked_from"
# The task ids a fork received from the conversation it was forked from: the
# ids in the first task reprojection after the fork was recorded. Written once.
# Only these ids are inherited; a task the fork creates later is its own.
CONVERSATION_INHERITED_TASK_IDS = "conversation_inherited_task_ids"


def record_conversation_fork(ctx: EventContext) -> bool:
    """Record that this session is a fork when ``ctx.source`` says so.

    The fact comes from the harness: a ``source`` listed in
    ``Platform.fork_session_start_sources`` (Pi and Prime Agent send it on
    their reprojection and SessionStart frames, Claude Code on
    ``--fork-session``). Returns True only when this call recorded it, so the
    caller can say it once. Costs one cached state read otherwise.
    """
    if ctx.agent_id or ctx.source not in platform_for(ctx.cli_type).fork_session_start_sources:
        return False
    if ctx.state_get(CONVERSATION_FORKED_FROM):
        return False
    ctx.state_set(CONVERSATION_FORKED_FROM, ctx.source)
    return True


def resolve_conversation_role(ctx: EventContext) -> str:
    """``main``, ``subagent`` or ``fork``: the one place autorun decides it.

    - ``subagent``: ``ctx.agent_id`` is set, the same test as
      ``resolve_prompt_author``.
    - ``fork``: this session recorded a fork fact (``record_conversation_fork``).
    - ``main``: otherwise, including every harness that sends no fork fact,
      so nothing changes where a fork cannot be told apart.
    """
    if ctx.agent_id:
        return "subagent"
    if ctx.state_get(CONVERSATION_FORKED_FROM):
        return "fork"
    return "main"


# === AUTORUN APP (Click-style Registration + Unified Dispatch) ===
class AutorunApp:
    """
    Click/Typer-style decorator framework with unified dispatch.

    DRY Features:
    - Single @app.command() decorator for all command types
    - Single @app.on() decorator for all event chains
    - Single _run_chain() method for all chain execution
    - Automatic command matching via CONFIG + aliases

    Usage:
        @app.command("/ar:stop")
        def handle_stop(ctx): ctx.autorun_active = False; return "Stopped"

        @app.on("PreToolUse")
        def enforce_policy(ctx): return ctx.deny("Blocked") if blocked else None
    """

    def __init__(self):
        self.command_handlers: Dict[str, Callable] = {}
        self.chains: Dict[str, List[Callable]] = {
            "PreToolUse": [],
            "Stop": [],
            "SessionStart": [],
            "PostToolUse": [],
            "UserPromptSubmit": [],
            # Compaction lifecycle. The cache guard invalidates its cached
            # measurement on these; they were missing here, so `on()` dropped
            # those registrations and the handlers never ran. Claude's
            # hooks.json does not subscribe to them yet either — wiring the
            # subscription is separate from accepting the handler.
            "PreCompact": [],
            "PostCompact": [],
            "PreCompress": [],
            # Model-invocation lifecycle. Antigravity uses the first
            # BeforeModel as its typed-prompt admission point and later calls
            # as context-injection points.
            "BeforeModel": [],
            # Harness-specific lifecycle frames. OpenCode's plugin is the only
            # sender today: it hands the daemon its server address on load and
            # withdraws it on dispose.
            "OpenCodeAttach": [],
            "OpenCodeDetach": [],
        }

    def command(self, *aliases: str, starts_agent_turn: bool = False):
        """Register callable aliases and whether their output starts model work."""

        def decorator(func: Callable):
            declared = command_starts_agent_turn(func)
            if declared != starts_agent_turn and hasattr(
                func, _COMMAND_STARTS_AGENT_TURN_ATTRIBUTE
            ):
                raise ValueError(
                    f"{func.__name__} cannot mix starts_agent_turn declarations"
                )
            setattr(func, _COMMAND_STARTS_AGENT_TURN_ATTRIBUTE, starts_agent_turn)
            for alias in aliases:
                self.command_handlers[alias] = func
            return func

        return decorator

    # Semantic aliases - all point to same decorator
    policy = block = workflow = command

    def on(self, event: str):
        """Register chain handler for event (DRY: single decorator)."""

        def decorator(func: Callable):
            # SubagentStop shares Stop chain
            target = "Stop" if event == "SubagentStop" else event
            if target not in self.chains:
                # Dropping the registration silently is how a handler ends up
                # installed, imported, and never called: declare the event in
                # self.chains above instead.
                raise ValueError(
                    f"{func.__name__} registers for unknown event {event!r}; "
                    f"known events: {sorted(self.chains)}"
                )
            self.chains[target].append(func)
            return func

        return decorator

    def _run_chain(self, ctx: EventContext, chain_name: str, *, flush_notifications: bool = True) -> Optional[Dict]:
        """Run a handler chain, return first non-None result ("first-wins" semantics).

        CHAIN RETURN VALUE CONTRACT
        ───────────────────────────
        Every handler registered with @app.on() must return one of:

          None   — "I don't apply here." Chain continues to the next handler.
                   Use when the handler's preconditions are not met (wrong tool,
                   policy allows, pattern didn't match, etc.).

          dict   — "I made a decision." Chain stops immediately; this dict is
                   returned as the daemon's response to the CLI.
                   Build via ctx.allow(), ctx.deny(), ctx.respond(), etc.

        _run_chain() itself returns:
          None   — No handler in the chain returned a dict (pass-through).
                   dispatch() will send {} to the daemon client, which exits 0
                   without printing anything, allowing the CLI to proceed normally.
          dict   — The first handler's decision dict.

        NOTE: deny-wins accumulation (TIER 2 in check_blocked_commands) is an
        internal pattern *within* a single handler, not part of the chain mechanism.
        That handler collects all matching rules, picks deny>warn, then returns
        a single dict (or None if nothing matched). The chain sees only one result.
        """
        for handler in self.chains.get(chain_name, []):
            result = handler(ctx)
            failure = (ctx.dispatch_cache or {}).get("state_read_failure")
            if failure is not None:
                raise failure
            if result is not None:
                return {k: v for k, v in result.items() if k != "_autorun_failure_code"}
        # Flush accumulated notifications if no handler returned a response
        if flush_notifications and ctx._chain_notifications:
            return ctx.notice()
        return None

    def _find_command(self, prompt: str, cli_type: str | None = None) -> Optional[CommandMatch]:
        """
        Find matching command handler (DRY: single lookup logic).

        Returns CommandMatch or None.
        """
        canonical_prompt = canonicalize_command_prompt(prompt, cli_type)

        # Check CONFIG command_mappings
        command = CONFIG["command_mappings"].get(canonical_prompt)
        if command and command in self.command_handlers:
            handler = self.command_handlers[command]
            return CommandMatch(
                handler,
                command,
                canonical_prompt,
                command_starts_agent_turn(handler),
                "",
            )

        # Check direct aliases. A bare-word alias (`ar`, no `/` or `:`) is a
        # command only as the whole prompt: as a prefix it read prose the
        # `ar <command>` spelling could not parse ("ar 2 tests fail") as help.
        for alias, handler in self.command_handlers.items():
            takes_arguments = "/" in alias or ":" in alias
            if canonical_prompt == alias or (takes_arguments and canonical_prompt.startswith(f"{alias} ")):
                return CommandMatch(
                    handler,
                    alias,
                    canonical_prompt,
                    command_starts_agent_turn(handler),
                    canonical_prompt[len(alias) :].lstrip(),
                )

        return None

    def user_only_command(self, match: CommandMatch) -> Optional[str]:
        """The guarded command ``match`` runs, as ``/ar:<entry>``, or None.

        Guarded commands are ``CONFIG["user_only_commands"]``; an entry with a
        second word guards that subcommand only. Matched by handler, so every
        spelling of a guarded command is guarded too: ``tasks`` for ``task``,
        a retired name, and a spelling a user maps in autorun.config.json to
        one of the file-policy ids ``/ar:file`` sets.
        """
        words = match.arguments.split()
        first_argument = words[0].lower() if words else ""
        for entry in CONFIG["user_only_commands"]:
            name, _, subcommand = entry.partition(" ")
            handler = self.command_handlers.get(CANONICAL_COMMAND_PREFIX + name)
            same_command = (handler is not None and match.handler is handler) or (
                name == "file" and CONFIG["command_mappings"].get(match.alias) in CONFIG["file_policy_words"]
            )
            if same_command and (not subcommand or first_argument == subcommand):
                return CANONICAL_COMMAND_PREFIX + entry
        return None

    def refuse_unless_user(self, ctx: EventContext, match: CommandMatch) -> Optional[str]:
        """The refusal for a guarded command the user did not write, else None.

        Every route that runs a command handler for a prompt asks this before
        running it, so the rule has one owner. A Skill-tool launch is never
        the user's, so its denial needs only ``user_only_command``.
        """
        command = self.user_only_command(match)
        if command is None:
            return None
        author = resolve_prompt_author(ctx)
        if author == "user":
            return None
        logger.info("Refused %s from %s in session %s", command, author, ctx.session_id)
        return user_only_refusal(command, ctx.cli_type)

    def dispatch(self, ctx: EventContext) -> Dict:
        """Route one event with a feature cache that cannot outlive the dispatch."""
        state = object.__getattribute__(ctx, "_state")
        previous = state.get(_DISPATCH_CACHE_KEY, _DISPATCH_CACHE_MISSING)
        state[_DISPATCH_CACHE_KEY] = {}
        try:
            from .session_manager import get_session_manager

            # A hook opens many state scopes; reuse their connection without
            # extending any write transaction across the handler chain.
            scope = (
                get_session_manager().operation_scope(timeout=state_lock_timeout(ctx))
                if isinstance(object.__getattribute__(ctx, "_store"), ThreadSafeDB)
                else contextlib.nullcontext()
            )
            with scope:
                return self._dispatch_with_cache(ctx)
        except SessionStateError as exc:
            from .client import is_tool_gate_event

            if not is_tool_gate_event(ctx.event):
                raise
            logger.error("Permission gate state evaluation failed: %s", exc)
            # A lost lock race clears by itself; advising a restart for it is
            # what turned load into a restart storm (see LOAD_EVENT_CODES).
            return daemon_failure_response(
                ctx.event, ctx.cli_type,
                f"autorun could not evaluate session state: {exc}",
                event_code=(
                    "state_lock_contended" if state_failure_is_contention(exc)
                    else "state_evaluation_failed"
                ),
            )
        finally:
            if previous is _DISPATCH_CACHE_MISSING:
                state.pop(_DISPATCH_CACHE_KEY, None)
            else:
                state[_DISPATCH_CACHE_KEY] = previous

    def _dispatch_with_cache(self, ctx: EventContext) -> Dict:
        """Dispatch implementation while the context's feature cache is active."""
        store = getattr(ctx, "_store", None)
        if store is None or not hasattr(store, "batch_writes"):
            return self._dispatch_unbatched(ctx)

        response = None
        handlers_finished = False
        try:
            batch = (
                store.batch_writes(
                    timeout=state_lock_timeout(ctx, floor=store._state_timeout)
                )
                if isinstance(store, ThreadSafeDB)
                else store.batch_writes()
            )
            with batch:
                response = self._dispatch_unbatched(ctx)
                handlers_finished = True
        except SessionStateError as exc:
            from .client import is_tool_gate_event

            # A failed handler has not evaluated the remaining guards.
            if not handlers_finished and is_tool_gate_event(ctx.event):
                raise
            # A finished decision survives a failed flush, with a notice.
            logger.error("State batch was not saved: %s", exc)
            if state_failure_is_contention(exc):
                detail = (
                    "The state lock was not acquired, so the batch never ran "
                    "and no staged value was accepted."
                )
            else:
                detail = (
                    "The affected values were discarded rather than kept in memory."
                )
            response = _attach_state_failure_notice(
                response,
                ctx,
                f"⚠️ autorun could not save session state at the end of this "
                f"{ctx.event} hook: {exc}. {detail}",
            )
        return response

    def _dispatch_unbatched(self, ctx: EventContext) -> Dict:
        """Dispatch implementation; caller may wrap store persistence batching."""
        event = ctx.event

        # UserPromptSubmit: run lifecycle boundaries before command handling so
        # both commands and ordinary prompts observe the same new-turn state.
        if event == "UserPromptSubmit":
            # A prompt that is a command keeps the chain's queued notices
            # for the command's own reply (command_response). Flushing them
            # here answered the prompt before the command ran, so a command
            # typed as the reply that ends a task's wait on the user did nothing.
            match = self._find_command(ctx.prompt.strip(), ctx.cli_type)
            result = self._run_chain(ctx, event, flush_notifications=match is None)
            if result is not None:
                return result
            if match:
                refusal = self.refuse_unless_user(ctx, match)
                if refusal is not None:
                    # A command reply, not a denial: it must never become a
                    # prompt block on a harness that blocks on a prompt denial.
                    return ctx.command_response(refusal)
                apply_command_match(ctx, match)
                response_text = match.handler(ctx)
                # Stop/estop handlers set _halt_ai=True to kill AI loop
                halt = getattr(ctx, "_halt_ai", False)
                if isinstance(response_text, CommandReply):
                    return ctx.command_response(
                        response_text.shown, continue_loop=not halt, ai_text=response_text.for_ai)
                return ctx.command_response(response_text, continue_loop=not halt)
            # Non-commands continue to AI
            return ctx.respond("allow")

        # Chain events: Run appropriate chain
        chain_name = "Stop" if event in ("Stop", "SubagentStop") else event
        if chain_name in self.chains:
            result = self._run_chain(ctx, chain_name)
            if result is not None:
                return result

        # Pass-through: return None when nothing fired.
        # Autorun subprocess exits 0 with NO stdout → Claude Code ignores it entirely.
        # This allows parallel hooks (e.g. RTK) to apply updatedInput without conflict.
        # RTK substitutes "ls -alh" → "rtk ls -alh" for 60-90% token savings on common cmds.
        # Contrast with UserPromptSubmit non-commands (line 1144) which still return explicit
        # allow — needed to signal the prompt was handled by the AI, not a command.
        return None


def daemon_failure_response(event: str, cli_type: str, message: str, event_code: str = "daemon_failure") -> dict:
    """The daemon's own failure answer, in the harness's schema.

    hook_entry's fast path prints whatever the daemon sends, so a lifecycle
    failure built from Claude's common fields reached Antigravity's Stop as
    continue/stopReason/suppressOutput/systemMessage. Handler responses are
    already filtered by ``respond()``; this does the same for failures. Tool
    gates are left as native failure signals: clients read the private failure-code field and
    apply the hook-local overload policy without consulting session state.
    """
    from .client import build_daemon_failure_response, is_tool_gate_event

    response = build_daemon_failure_response(event, cli_type, message, event_code=event_code)
    if is_tool_gate_event(event):
        return response
    native = validate_hook_response(event, response, cli_type)
    native["_autorun_failure_code"] = event_code
    return native


# === DAEMON ===
class AutorunDaemon:
    """
    AsyncIO Unix socket daemon for fast hook handling.

    Reuses one process across hooks to avoid repeated interpreter startup.

    Lifecycle:
    - Tracks active Claude session PIDs via active_pids set
    - Watchdog runs every 60s: cleans dead PIDs, idle shutdown after 30min
    - Signal handlers (SIGTERM/SIGINT) trigger graceful async_stop()
    - atexit registration ensures cleanup on unexpected exit

    Shutdown Mechanism:
    - Signals (SIGTERM/SIGINT): Handled via loop.add_signal_handler() for async safety
    - Watchdog timeout: Calls async_stop() directly from async context
    - atexit: Fallback cleanup for unexpected termination
    """

    # cache_expiry_reminder.IdleSessions, made at the first hook.
    _idle_sessions: Any = None

    def __init__(self, app: AutorunApp):
        """
        Initialize daemon with app and shared state.

        Args:
            app: AutorunApp instance with registered handlers
        """
        self.app = app
        self.running = False
        self.last_activity = time.time()
        self.active_pids: Set[int] = set()
        self._seen_sessions: "OrderedDict[str, None]" = OrderedDict()
        self._server = None
        self._daemon_lock = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._shutdown_event: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.store = ThreadSafeDB()
        self._cleanup_registered = False
        # event -> {running dispatch: (when its own budget, counted from the
        # moment it got its slot, runs out; its session)}. A dispatch past
        # that still holds its slot until its thread ends.
        self._active_dispatches: Dict[str, Dict[asyncio.Future, tuple[float, str]]] = {}
        # Keyed by (event, session): one session's slow handler backs off that
        # session only. The per-event semaphore is what bounds stuck threads.
        self._dispatch_circuit_open_until: Dict[tuple[str, str], float] = {}
        self._dispatch_semaphores: Dict[str, tuple[int, asyncio.Semaphore]] = {}

    def _slots_stalled(self, event: str, max_concurrent: int) -> bool:
        """Whether every slot for ``event`` is held by a handler that is stuck.

        Waiting cannot free such a slot, so this is a stall that needs a
        restart; anything less is load that clears by itself. The budget is
        counted from slot acquisition (from arrival, every holder in an
        ordinary queue looks overdue by the time a later request gives up),
        and a holder counts as stuck only once it is past its budget by
        ``daemon_dispatch_stall_grace_seconds``: a loaded machine runs
        handlers at a multiple of their budget and they still finish.
        """
        active = self._active_dispatches.get(event, {})
        stuck_before = time.monotonic() - float(CONFIG["daemon_dispatch_stall_grace_seconds"])
        overdue = sum(1 for until, _session in active.values() if until <= stuck_before)
        return overdue >= max_concurrent

    def _session_has_overdue_dispatch(self, event: str, session_id: str) -> bool:
        """Whether this session already holds an ``event`` slot past its budget.

        Its answer was already given up on; letting it take another slot is
        how one hung session fills them all once its cooldown lapses.
        """
        now = time.monotonic()
        return any(
            session == session_id and until <= now
            for until, session in self._active_dispatches.get(event, {}).values()
        )

    def _note_session(self, session_key: str, cli_type: str) -> None:
        """Log each session once at INFO, remembering at most VOLATILE_MAX_ENTRIES."""
        if session_key in self._seen_sessions:
            self._seen_sessions.move_to_end(session_key)
            return
        self._seen_sessions[session_key] = None
        while len(self._seen_sessions) > VOLATILE_MAX_ENTRIES:
            self._seen_sessions.popitem(last=False)
        logger.info("New session %s (cli=%s)", session_key, cli_type)

    async def _dispatch_with_timeout(self, ctx: EventContext, cli_type: str):
        """Run one handler with bounded per-event concurrency and timeout containment."""
        event = ctx.event
        timeout = dispatch_timeout_for_event(event)
        cooldown = float(CONFIG["daemon_dispatch_timeout_cooldown_seconds"])
        max_concurrent = max(1, int(CONFIG["daemon_dispatch_max_concurrent_per_event"]))
        deadline = time.monotonic() + timeout
        if ctx.deadline_monotonic is not None:
            deadline = min(deadline, ctx.deadline_monotonic)
        object.__setattr__(ctx, "_deadline_monotonic", deadline)
        circuit_key = (event, ctx.session_id)

        def circuit_response():
            return daemon_failure_response(
                event,
                cli_type,
                f"Daemon handler for '{event}' is temporarily contained",
                event_code="daemon_dispatch_contained",
            )

        def unavailable_response():
            if not self._slots_stalled(event, max_concurrent):
                return circuit_response()
            logger.error(f"Every '{event}' slot is held by a handler past its deadline")
            return daemon_failure_response(
                event,
                cli_type,
                f"Every handler slot for '{event}' is held by a handler that has "
                "run past its deadline and is not finishing",
                event_code="daemon_dispatch_stalled",
            )

        circuit_deadline = self._dispatch_circuit_open_until.get(circuit_key, 0.0)
        if time.monotonic() < circuit_deadline:
            return circuit_response()
        if circuit_deadline:
            self._dispatch_circuit_open_until.pop(circuit_key, None)
        if self._session_has_overdue_dispatch(event, ctx.session_id):
            return unavailable_response()

        semaphore_entry = self._dispatch_semaphores.get(event)
        if semaphore_entry is None or semaphore_entry[0] != max_concurrent:
            semaphore_entry = (max_concurrent, asyncio.Semaphore(max_concurrent))
            self._dispatch_semaphores[event] = semaphore_entry
        semaphore = semaphore_entry[1]
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=max(0.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            return unavailable_response()

        circuit_deadline = self._dispatch_circuit_open_until.get(circuit_key, 0.0)
        if time.monotonic() < circuit_deadline:
            semaphore.release()
            return circuit_response()

        loop = asyncio.get_running_loop()
        try:
            dispatch = loop.run_in_executor(None, self.app.dispatch, ctx)
        except Exception:
            semaphore.release()
            raise
        active = self._active_dispatches.setdefault(event, {})
        # The deadline this request gives up on, so the slot counts as overdue
        # from the moment the caller is told the handler timed out.
        active[dispatch] = (deadline, ctx.session_id)

        def release(completed: asyncio.Future) -> None:
            semaphore.release()
            current = self._active_dispatches.get(event)
            if current is None:
                return
            current.pop(completed, None)
            if not current:
                self._active_dispatches.pop(event, None)

        dispatch.add_done_callback(release)
        try:
            response = await asyncio.wait_for(
                asyncio.shield(dispatch),
                timeout=max(0.0, deadline - time.monotonic()),
            )
        except asyncio.TimeoutError:
            now = time.monotonic()
            # Drop expired entries so sessions that never return cannot grow this.
            for key in [k for k, until in self._dispatch_circuit_open_until.items() if until <= now]:
                del self._dispatch_circuit_open_until[key]
            self._dispatch_circuit_open_until[circuit_key] = now + cooldown
            logger.error(f"Handler for '{event}' timed out after {timeout:g}s")
            return daemon_failure_response(
                event,
                cli_type,
                f"Daemon handler for '{event}' timed out after {timeout:g}s",
                event_code="daemon_dispatch_timeout",
            )
        else:
            self._dispatch_circuit_open_until.pop(circuit_key, None)
            return response

    def _run_pi_task_operation(self, ctx: EventContext, operation: str, payload: dict) -> dict:
        """Run one negotiated Pi task query/reprojection in an executor thread."""
        from .task_lifecycle import TaskLifecycle

        manager = TaskLifecycle(ctx=ctx)
        if operation == "task_reproject_v1":
            records = payload.get("task_records")
            if not isinstance(records, list):
                raise TypeError("task_reproject_v1 requires task_records list")
            source = platform_for(ctx.cli_type).task_record_source
            # A /fork reprojects the parent's history under the fork's new
            # session id, before its SessionStart: record the fork from this
            # frame's source, and mark the rows inherited rather than owned.
            record_conversation_fork(ctx)
            inherited_ids: list = []
            if resolve_conversation_role(ctx) == "fork":
                stored = ctx.state_get(CONVERSATION_INHERITED_TASK_IDS)
                if isinstance(stored, list):
                    inherited_ids = stored
                else:  # the first reprojection since the fork: the boundary
                    inherited_ids = sorted({
                        str(record.get("id")) for record in records
                        if isinstance(record, dict) and record.get("id")
                    })
                    ctx.state_set(CONVERSATION_INHERITED_TASK_IDS, inherited_ids)
            manager.replace_task_projection(
                records,
                source=source,
                inherited_from="the conversation this one was forked from" if inherited_ids else None,
                inherited_ids=inherited_ids,
            )
            return {
                "_autorun_bridge": {
                    "operation": "task_reproject_v1",
                    "count": len(records),
                }
            }

        if operation == "task_next_id_v1":
            # The extension's TaskCreate asks before it returns, so the id the
            # model sees is the session's next integer, minted by the state
            # owner, not a random string minted in TypeScript.
            return {
                "_autorun_bridge": {
                    "operation": "task_next_id_v1",
                    "task_id": manager.next_task_id(),
                }
            }

        if operation == "task_get_v1":
            task_id = str(payload.get("task_id") or "").strip()
            if not task_id:
                raise ValueError("task_get_v1 requires task_id")
            return {
                "_autorun_bridge": {
                    "operation": "task_get_v1",
                    "task": manager.tasks.get(task_id),
                }
            }

        return {
            "_autorun_bridge": {
                "operation": "task_list_v1",
                **manager.task_projection(limit=100),
            }
        }

    @staticmethod
    def _pi_task_snapshots(ctx: EventContext, task_ids: list[str]) -> list[dict]:
        """Read Pi-family task projections in one lifecycle snapshot.

        Runs outside the asyncio event loop (thread pool); the single-receipt
        path is the one-element case, so there is one reader for both.
        """
        from .task_lifecycle import TaskLifecycle

        tasks = TaskLifecycle(ctx=ctx).tasks
        return [tasks[task_id] for task_id in task_ids if task_id in tasks]

    def _note_idle_session(self, ctx: EventContext, response: "dict | None" = None) -> None:
        """Track which sessions sit idle, for the notice before their cache expires."""
        try:
            if self._idle_sessions is None:
                from .cache_expiry_reminder import IdleSessions

                self._idle_sessions = IdleSessions()
            match = (
                self.app._find_command((ctx.prompt or "").strip(), ctx.cli_type)
                if ctx.event == "UserPromptSubmit" else None
            )
            self._idle_sessions.observe(
                ctx,
                # Every other harness also sends the command to the model; a Stop follows.
                starts_no_turn=match is not None and not match.starts_agent_turn and ctx.cli_type in ("pi", "prime"),
                still_working=ctx.fully_idle is False
                or (response or {}).get("decision") in ("block", "deny", "continue"),
            )
        except Exception as exc:
            # A reminder must never cost the hook its answer.
            logger.warning("Idle session not tracked: %s", exc)

    def _pid_exists(self, pid: int) -> bool:
        """Check if process with given PID exists.

        Uses psutil for cross-platform correctness. On Windows, os.kill(pid, 0)
        sends CTRL_C_EVENT (signal 0 = CTRL_C_EVENT) instead of checking
        existence, which causes a spurious KeyboardInterrupt.
        """
        import psutil

        return psutil.pid_exists(pid)

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """Handle single hook request.

        Note: Server uses READ_BUFFER_LIMIT (1GB) to accept large payloads,
        then truncates transcript to ~64KB after reading (see normalize_hook_payload).
        """
        import time

        start_time = time.time()
        self.last_activity = start_time
        event = "unknown"
        tool = ""
        cli_type = "claude"
        payload = None
        # None is pass-through only when dispatch completes; cancellation fails closed.
        response = None
        skip_response = False
        shutdown_requested = False

        try:
            # Read payload (READ_BUFFER_LIMIT set on server to accept large payloads)
            # Truncates transcript to ~64KB AFTER reading (see normalize_hook_payload below)
            try:
                data = await reader.readuntil(b"\n")
            except asyncio.IncompleteReadError as e:
                # A client that hangs up mid-send (its own deadline passed while
                # it wrote a large payload) is a disconnect, not a handler error.
                if e.partial:
                    logger.warning(
                        "Client disconnected after sending %d of its payload bytes",
                        len(e.partial),
                    )
                else:
                    logger.debug("Client disconnected before sending daemon payload")
                skip_response = True
                return
            payload = json.loads(data.decode())
            if payload.get(ipc.ROUND_TRIP_PROBE_KEY):
                response = {ipc.ROUND_TRIP_PROBE_KEY: True}
                return
            shutdown_key = CONFIG["daemon_shutdown_request_key"]
            if shutdown_key in payload:
                shutdown_requested = payload[shutdown_key] == os.getpid()
                response = {shutdown_key: os.getpid()} if shutdown_requested else {}
                return

            event = payload.get("hook_event_name", "unknown")
            tool = payload.get("tool_name", "")

            from .client import _log_hook_lifecycle

            _log_hook_lifecycle("DAEMON PROCESSING START", Event=event, Tool=tool)

            # Debug logging (lazy % formatting avoids str(payload) when debug is off)
            logger.debug("Daemon received payload (%d bytes): %s", len(data), payload)

            # The process that launched this hook keeps the daemon alive while
            # it lives. Codex starts each hook from a fresh process, so this is
            # one PID per call there, not per session: log it only at DEBUG.
            from .client import resolve_launcher_pid

            resolve_launcher_pid(payload)
            pid = payload.get("_pid")
            if pid and pid not in self.active_pids:
                self.active_pids.add(pid)
                logger.debug("Hook launcher PID %s (tracked: %d)", pid, len(self.active_pids))

            # Normalize payload (includes transcript truncation and CLI detection)
            normalized = normalize_hook_payload(payload)
            cli_type = normalized["cli_type"]
            # Per-call lines at INFO rotated the 5 MB log every hour or two at
            # sixty sessions, erasing the history an outage needs.
            logger.debug("handle_client: cli_type=%s event=%s tool=%s", cli_type, event, tool)

            # Resolve session identity (supports tri-layer for resume robustness)
            raw_session_id = normalized["session_id"]
            identity = resolve_session_identity(
                pid=pid,
                process_started_at_units=payload.get("_pid_started_at_units"),
                fallback_id=raw_session_id,
                transcript_path=normalized.get("transcript_path"),
            )
            self._note_session(identity.key, cli_type)

            # Build context with shared store for magic state persistence
            # _cwd is injected by client.py:197 and used by plan_export.py:project_dir
            ctx = EventContext(
                session_id=identity.key,
                session_identity_authority=identity.authority,
                event=normalized["hook_event_name"],
                prompt=normalized["prompt"],
                tool_name=normalized["tool_name"],
                tool_input=normalized["tool_input"],
                tool_input_envelopes=normalized["tool_input_envelopes"],
                tool_result=normalized["tool_result"],
                session_transcript=normalized["session_transcript"],
                store=self.store,
                cli_type=cli_type,
                # The Python client wrapper adds "_cwd"; a raw socket client
                # such as the OpenCode plugin sends plain "cwd". Accept both so
                # a frame that took the short path is not left without a cwd.
                cwd=normalized.get("cwd"),
                deadline_monotonic=monotonic_deadline(payload.get(HOOK_DEADLINE_PAYLOAD_KEY)),
                permission_mode=normalized["permission_mode"],
                source=normalized["source"],
                agent_id=normalized["agent_id"],
                agent_type=normalized["agent_type"],
                prompt_author=normalized["prompt_author"],
                active_tools=normalized["active_tools"],
                host_task_list_tool=normalized["host_task_list_tool"],
                harness_entrypoint=normalized["harness_entrypoint"],
                transcript_path=normalized.get("transcript_path"),
                agent_transcript_path=normalized.get("agent_transcript_path"),
                last_response_usage=normalized["last_response_usage"],
                stop_hook_active=normalized["stop_hook_active"],
                last_assistant_message=normalized["last_assistant_message"],
                background_tasks=normalized["background_tasks"],
                session_crons=normalized["session_crons"],
                fully_idle=normalized["fully_idle"],
                server_url=payload.get("server_url", ""),
                harness_pid=payload.get("_pid"),
                harness_started_at_units=payload.get("_pid_started_at_units"),
            )

            # Dispatch — run in thread pool to avoid blocking the asyncio event loop.
            # Synchronous/blocking work in handlers (file I/O, locks) runs in a thread.
            capabilities = payload.get("inprocess_capabilities")
            operation = payload.get("inprocess_operation")
            # In-process task operations are a negotiated capability, not a
            # harness name: the shared Pi-family extension (pi, prime, ...)
            # declares task_operations_v1, and any adapter that declares it
            # gets the same Python-owned task projection.
            task_operations = (
                isinstance(capabilities, list) and "task_operations_v1" in capabilities
            )
            if (
                task_operations
                and operation in {
                    "task_next_id_v1", "task_get_v1", "task_list_v1", "task_reproject_v1",
                }
            ):
                loop = asyncio.get_running_loop()
                response = await asyncio.wait_for(
                    loop.run_in_executor(
                        None,
                        self._run_pi_task_operation,
                        ctx,
                        operation,
                        payload,
                    ),
                    timeout=dispatch_timeout_for_event(event),
                )
            else:
                response = await self._dispatch_with_timeout(ctx, cli_type)
                self._note_idle_session(ctx, response)
            task_platform = platform_for(cli_type)
            if (
                task_operations
                and event == "PostToolUse"
                and ctx.tool_name
                in (task_platform.task_create_tools | task_platform.task_update_tools)
            ):
                task_updates = ctx.tool_input.get("taskUpdates")
                task_ids = []
                if isinstance(task_updates, list):
                    task_ids = [
                        str(item.get("taskId") or item.get("id"))
                        for item in task_updates
                        if isinstance(item, dict) and (item.get("taskId") or item.get("id"))
                    ]
                task_id = ctx.tool_input.get("taskId") or ctx.tool_input.get("id")
                if not task_ids and task_id:
                    task_ids = [str(task_id)]
                if not task_ids and isinstance(ctx.tool_result, dict):
                    task = ctx.tool_result.get("task")
                    if isinstance(task, dict):
                        task_ids = [str(task.get("id"))] if task.get("id") else []
                # An unreadable projection means "unconfirmed", which is the
                # empty-list path below — not the loss of the whole frame. The
                # read raising here replaced the entire response with a generic
                # daemon failure carrying no `_autorun_bridge` key, so the
                # extension could not even report the receipt as unconfirmed.
                # Only the caller can say what a failed read means; the reader
                # itself must not decide, because a Stop gate that cannot see
                # the tasks must never conclude there are none.
                try:
                    snapshots = await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(
                            None,
                            self._pi_task_snapshots,
                            ctx,
                            task_ids,
                        ),
                        timeout=dispatch_timeout_for_event(event),
                    )
                except (SessionStateError, asyncio.TimeoutError) as exc:
                    logger.warning(
                        "Task snapshot read for %s was not available: %s",
                        ctx.session_id,
                        exc,
                    )
                    snapshots = []
                if isinstance(task_updates, list):
                    # Bulk receipts confirm with the list shape. Unknown ids
                    # were materialized as ghosts by the handler above, so a
                    # healthy dispatch always yields one snapshot per id; an
                    # empty list means the handler recorded nothing, and the
                    # extension rightly reports that as unconfirmed.
                    response = dict(response or {})
                    response["_autorun_bridge"] = {"task_snapshots": snapshots}
                elif snapshots:
                    response = dict(response or {})
                    response["_autorun_bridge"] = {"task_snapshot": snapshots[0]}
            if (
                response is not None
                and event == "UserPromptSubmit"
                and isinstance(capabilities, list)
                and "response_projection_v2" in capabilities
            ):
                match = self.app._find_command(ctx.prompt.strip(), cli_type)
                if match is not None:
                    response = dict(response)
                    response["_autorun_bridge"] = {
                        "starts_agent_turn": match.starts_agent_turn
                    }

        except asyncio.CancelledError:
            response = daemon_failure_response(
                event, cli_type, "Daemon is restarting; request evaluation did not finish",
                event_code="daemon_dispatch_contained",
            )
            raise
        except asyncio.LimitOverrunError as e:
            # Buffer size exceeded - provide actionable guidance
            current_mb = READ_BUFFER_LIMIT // (1024 * 1024)
            logger.error(f"Buffer overflow: Session transcript exceeded {current_mb}MB limit", exc_info=True)
            message = (
                f"Daemon buffer overflow: Session transcript exceeded {current_mb}MB.\n\n"
                f"SOLUTION: Increase buffer size with environment variable:\n"
                # REQUIREMENT: name the installed entry point, never a
                # repo-relative script. `plugins/autorun/scripts/` has never
                # existed (the module is src/autorun/restart_daemon.py), and a
                # user who installed from PyPI has no checkout to run it from
                # either. Enforced by
                # test_recovery_messages_are_reachable.py.
                f"  export AUTORUN_BUFFER_LIMIT={READ_BUFFER_LIMIT * 2}  # {current_mb * 2}MB\n"
                f"  # Then restart the daemon in a terminal: autorun --restart-daemon\n\n"
                f"Current limit: {current_mb}MB (READ_BUFFER_LIMIT={READ_BUFFER_LIMIT:,} bytes)\n"
                f"Details: {e}"
            )
            response = daemon_failure_response(event, cli_type, message)
        except Exception as e:
            logger.error(f"Handler error: {e}", exc_info=True)
            response = daemon_failure_response(event, cli_type, f"Daemon error: {e}")

        finally:
            if skip_response:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
            else:
                # None = pass-through: send {} so client exits 0 with no stdout output
                final = response if response is not None else {}
                # Only a client that sends the hook deadline strips the private
                # failure field; an older hook (1.0.0rc3 and before, still launched
                # by sessions started before an upgrade) prints the response as is,
                # and Codex rejects a hook output with an unknown field.
                if "_autorun_failure_code" in final and HOOK_DEADLINE_PAYLOAD_KEY not in (payload or {}):
                    final = {k: v for k, v in final.items() if k != "_autorun_failure_code"}
                # Debug logging (ALWAYS enabled)
                response_json = json.dumps(final)
                logger.debug(f"Daemon sending response ({len(response_json)} bytes): {response_json}")

                try:
                    writer.write(response_json.encode() + b"\n")
                    await writer.drain()
                except (ConnectionResetError, BrokenPipeError):
                    logger.warning(f"Client disconnected before daemon response could be delivered (event={event}, cli={cli_type})")
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass  # Ignore errors on close (connection may already be gone)

                duration = (time.time() - start_time) * 1000
                from .client import _log_hook_lifecycle

                _log_hook_lifecycle("DAEMON PROCESSING END", Event=event, Duration=f"{duration:.2f}ms")

            # Close this connection before start() enters async_stop(), whose
            # server.wait_closed() waits for connected clients on Python 3.12+.
            if shutdown_requested and self._shutdown_event:
                self._shutdown_event.set()

    async def watchdog(self):
        """
        PID-aware lifecycle management.

        - Cleans up dead PIDs (crashed Claude sessions)
        - Shuts down when all sessions exit AND idle timeout reached
        - Checks shutdown event for graceful termination
        """
        try:
            while self.running:
                # Use wait_for with shutdown event for responsive shutdown
                try:
                    await asyncio.wait_for(self._shutdown_event.wait() if self._shutdown_event else asyncio.sleep(60), timeout=60.0)
                    # If shutdown event was set, exit loop
                    if self._shutdown_event and self._shutdown_event.is_set():
                        break
                except asyncio.TimeoutError:
                    pass  # Normal timeout, continue with cleanup

                if not self.running:
                    break

                now = time.time()
                # Recreate the disk reserve once space has returned.
                await asyncio.get_running_loop().run_in_executor(None, disk_reserve_arm)
                if self._idle_sessions is not None:
                    await asyncio.get_running_loop().run_in_executor(
                        None, self._idle_sessions.notify_due, self._pid_exists)

                # Clean dead PIDs
                dead = {pid for pid in self.active_pids if not self._pid_exists(pid)}
                if dead:
                    logger.info(f"Cleaned {len(dead)} dead PIDs: {dead}")
                self.active_pids -= dead

                # Shutdown when no active sessions AND idle timeout
                if not self.active_pids and (now - self.last_activity > IDLE_TIMEOUT):
                    logger.info("Idle timeout reached, shutting down")
                    await self.async_stop()
                    break
        except asyncio.CancelledError:
            logger.info("Watchdog task cancelled")
            raise

    async def async_stop(self):
        """
        Async graceful shutdown with proper cleanup ordering.

        Cleans up in order:
        1. Set shutdown flag and event
        2. Cancel watchdog task
        3. Close server and wait for connections to drain
        4. Remove socket file
        5. Release and remove lockfile
        """
        if not self.running:
            return  # Already stopping/stopped

        logger.info("Daemon stopping (async)")
        self.running = False

        # Signal shutdown event
        if self._shutdown_event:
            self._shutdown_event.set()

        # Cancel watchdog task
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass

        # Close server gracefully
        if self._server:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=5.0)
            except asyncio.TimeoutError:
                logger.warning("Server close timed out")

        # Cleanup files
        self._cleanup_files()

    def stop(self):
        """
        Synchronous stop - schedules async_stop on the event loop.

        Use this from signal handlers or non-async contexts.
        For async contexts, use async_stop() directly.
        """
        logger.info("Daemon stopping (sync)")
        self.running = False

        # Signal shutdown event
        if self._shutdown_event:
            self._shutdown_event.set()

        # Schedule async cleanup if we have a loop
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(lambda: asyncio.create_task(self.async_stop()))
        else:
            # Fallback to sync cleanup if no loop
            self._cleanup_files()

    def _cleanup_files(self):
        """
        Remove the socket/port, token and PID files, then release the lock.

        Only while this daemon holds the lifecycle lock: the files are shared
        by name, and once the lock is released a replacement daemon may have
        written its own. async_stop and atexit both call this, and an executor
        thread can keep the process alive between them, so the second call
        must find nothing it owns. Never unlink the flock path after release:
        it can already name a successor's newly acquired lock inode.
        """
        if self._daemon_lock is None:
            return
        ipc.cleanup_socket()
        try:
            LOCK_PATH.unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"Failed to remove PID file {LOCK_PATH}: {e}")
        try:
            self._daemon_lock.release()
        except Exception:
            pass
        self._daemon_lock = None

    def _acquire_daemon_lock(self) -> bool:
        """
        Acquire exclusive daemon lock using filelock (cross-platform).

        Returns:
            bool: True if lock acquired, False if another daemon running

        Uses filelock on a dedicated lock file (daemon.flock) for cross-platform
        atomic locking. PID is written to daemon.lock for consumer discovery
        (restart_daemon.py, client.py, install.py all read daemon.lock for PID).
        Falls back to socket connect test if lock unavailable (NFS).
        """
        from filelock import FileLock, Timeout

        from . import disk_reserve

        flock_path = ipc.daemon_flock_path(LOCK_PATH)
        for attempt in (1, 2):
            try:
                self._daemon_lock = FileLock(str(flock_path), timeout=0)
                self._daemon_lock.acquire()
                break
            except Timeout:
                self._daemon_lock = None
                return False
            except OSError as e:
                logger.warning(f"Daemon lock {flock_path} could not be created or locked "
                               f"(errno {e.errno}, {e.strerror or e}); on NFS this can mean "
                               f"the filesystem does not support locks")
                self._daemon_lock = None
                # A full disk fails the lock file's creation; the reserve
                # frees room for it, and the retry runs once.
                if (attempt == 1 and disk_reserve.is_out_of_space(e)
                        and disk_reserve.release_if_exhausted(flock_path, error=e)):
                    continue
                return self._socket_connect_test()
        # Write PID to daemon.lock for discovery by other processes.
        # Separate from flock acquisition so write failure doesn't release the lock.
        # Pre-validate: ensure parent dir exists and is writable (the flock file lives
        # in the same dir, so this should always succeed, but guards against edge cases
        # like dir deleted between flock acquire and PID write).
        pid = os.getpid()
        try:
            lock_dir = LOCK_PATH.parent
            if not lock_dir.is_dir():
                lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                logger.info(f"Created missing daemon dir: {lock_dir}")
            # "<pid> <start-time-units>", not a bare pid. A pid alone does not
            # identify a process: the number is reused, aggressively so on
            # Windows, and a reader that only asks whether the pid exists
            # believes any unrelated process that inherited the number. A stale
            # file then reads as a live daemon forever, so no client ever
            # spawns one -- the wedged state that produced "no daemon was
            # spawned by this client" on every attempt. The start time is what
            # makes the pair unique, and client.py already carries the same
            # units for the harness pid.
            LOCK_PATH.write_text(f"{pid} {_process_start_units(pid)}", encoding="utf-8")
            # Verify the write succeeded (guards against silent truncation or wrong inode)
            written = LOCK_PATH.read_text(encoding="utf-8").strip()
            if written.split()[0] != str(pid):
                logger.error(f"PID file verification failed: wrote {pid}, read back '{written}'")
            else:
                logger.info(f"Wrote PID {pid} to {LOCK_PATH}")
        except OSError as e:
            logger.warning(f"Failed to write PID to {LOCK_PATH}: {e}")
        return True

    def _socket_connect_test(self) -> bool:
        """
        Fallback daemon check via socket connection test.

        Returns:
            bool: True if no daemon running (can proceed), False if daemon running
        """
        return ipc.socket_connect_test()

    def _cleanup_stale_socket(self):
        """
        Remove stale socket from crashed daemon.

        Uses lockfile for atomic check - if we can acquire lock,
        any existing socket is stale. Falls back to socket test if needed.
        """
        if not self._acquire_daemon_lock():
            raise RuntimeError("Another daemon is already running")
        # Clean up any stale IPC socket/port file from a previous crash
        ipc.cleanup_socket()

    def _register_atexit_cleanup(self):
        """Register atexit handler for cleanup on unexpected exit."""
        if self._cleanup_registered:
            return
        import atexit

        atexit.register(self._cleanup_files)
        self._cleanup_registered = True
        logger.debug("Registered atexit cleanup handler")

    def _setup_signal_handlers(self):
        """
        Set up async-safe signal handlers.

        Uses loop.add_signal_handler() for proper asyncio integration.
        Handles SIGTERM, SIGINT, and SIGHUP.
        """
        if not self._loop:
            return

        def handle_signal(sig_name: str):
            """Signal handler that schedules async shutdown."""
            logger.info(f"Received {sig_name}")
            asyncio.create_task(self.async_stop())

        try:
            self._loop.add_signal_handler(signal.SIGTERM, lambda: handle_signal("SIGTERM"))
            self._loop.add_signal_handler(signal.SIGINT, lambda: handle_signal("SIGINT"))
            # SIGHUP for graceful restart (just log for now)
            self._loop.add_signal_handler(signal.SIGHUP, lambda: logger.info("Received SIGHUP (ignored)"))
            logger.debug("Signal handlers registered")
        except NotImplementedError:
            # Windows doesn't support add_signal_handler
            logger.warning("Async signal handlers not supported on this platform")

    async def start(self):
        """
        Start daemon server with proper lifecycle management.

        Sets up:
        - Shutdown event for coordinated termination
        - Signal handlers for SIGTERM/SIGINT
        - atexit cleanup registration
        - Watchdog task for PID cleanup and idle shutdown
        """
        self._cleanup_stale_socket()

        # Get event loop reference for signal handling
        self._loop = asyncio.get_running_loop()

        # Create shutdown coordination event
        self._shutdown_event = asyncio.Event()

        # Register cleanup handlers
        self._register_atexit_cleanup()
        self._setup_signal_handlers()

        # Only the singleton winner builds the parser, before any hook can
        # spend its dispatch budget waiting for grammar construction.
        from .command_detection import warm_parser

        warm_parser()

        # Start server with large buffer to accept full payloads before truncation
        # Default 64KB too small - client sends full transcript, we truncate after reading
        for attempt in (1, 2):
            try:
                self._server = await ipc.start_server(self.handle_client, limit=READ_BUFFER_LIMIT)
                break
            except OSError as exc:
                from . import disk_reserve

                endpoint = ipc.SOCKET_PATH if ipc.HAS_UNIX_SOCKETS else ipc.PORT_FILE
                if (attempt == 2 or not disk_reserve.is_out_of_space(exc)
                        or not disk_reserve.release_if_exhausted(endpoint.parent, error=exc)):
                    raise
        self.running = True

        # Start watchdog as tracked task
        self._watchdog_task = asyncio.create_task(self.watchdog())
        asyncio.get_running_loop().run_in_executor(None, disk_reserve_arm)

        logger.info(f"Daemon started on {ipc.get_address()}")

        try:
            async with self._server:
                # Wait for shutdown event instead of serve_forever
                # This allows graceful termination
                await self._shutdown_event.wait()
        except asyncio.CancelledError:
            logger.info("Server task cancelled")
        finally:
            # Ensure cleanup happens
            await self.async_stop()


# Global app instance
app = AutorunApp()
