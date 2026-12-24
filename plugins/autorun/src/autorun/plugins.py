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
Command and hook handlers registered on the autorun app.

State fields persist through EventContext attribute access
(``ctx.file_policy = "SEARCH"``).

Handlers:
- File policy: ALLOW/JUSTIFY/SEARCH with PreToolUse enforcement
- Command blocking: session/global block, allow, clear and status
- Autorun: the three-stage workflow
- Task commands and the Stop loop guard
"""

import json
import re
import fnmatch
import shlex
import textwrap
import time
from dataclasses import dataclass
from functools import lru_cache, cache
from pathlib import Path
from typing import Optional, Dict, Callable

from .core import (
    app,
    apply_command_match,
    canonicalize_command_prompt,
    command_starts_agent_turn,
    CommandReply,
    EventContext,
    logger,
    format_command_for_cli,
    format_commands_for_cli,
    format_suggestion,
    resolve_conversation_role,
    resolve_prompt_author,
    user_only_refusal,
)
from .command_docs import CommandEntry, command_help_inventory
from .config import (
    CONFIG,
    BASH_TOOLS,
    MESSAGE_DEDUP_DEFAULT_REPEAT_EVERY_MATCHES,
    reload_user_config,
    WRITE_TOOLS,
    FILE_TOOLS,
    PLAN_TOOLS,
    PATTERN_DISPLAY_MAX_LEN,
    CODEX_TRANSCRIPT_ALLOW_GRACE_SECONDS,
)
from .platforms import (
    TASK_CREATE_CAPABILITY_ROLES,
    TASK_UPDATE_CAPABILITY_ROLES,
    is_task_progress_tool,
    is_task_tool,
    platform_for,
    task_capability_is_known,
    task_enforcement_capability_available,
    task_progress_capability_available,
    writes_whole_task_list,
)
from .session_manager import SessionPersistenceError, SessionStateError, get_session_manager, session_state, state_lock_timeout
from .scoped_allow import (
    ScopeSpec,
    ScopedAllow,
    looks_like_scope,
    parse_scope_args,
    parse_scope_tokens,
)
from .command_detection import (
    command_matches_pattern,
    command_tokens_for,
    extract_commands,
    shell_command_from_tool_input,
)
from .integrations import (
    check_conditions,
    check_when_predicate,
    default_integrations,
    invalidate_caches,
    load_all_integrations,
)
from .platforms import is_shell_tool
from .message_delivery import MessageDelivery, claim_message_delivery, forget_message_deliveries
from .task_pause import (
    TaskPauseIdentityError,
    activate_task_pause,
    resume_task_pause,
    task_enforcement_is_paused,
    task_pause_allows_stop,
    task_pause_guidance,
    task_pause_status,
)
from .transcript_commands import current_turn_assistant_text, first_non_empty_line, latest_transcript_command

# Import plan_export to register its @app.on() handlers with daemon
from . import plan_export  # noqa: F401

# Import task_lifecycle and register hooks (if enabled)
from . import task_lifecycle  # noqa: F401

task_lifecycle.register_hooks(app)  # Register task lifecycle hooks


def _task_cli_hint(ctx: EventContext) -> str | None:
    """Return explicit CLI hint for task-tool classification, if one was supplied."""
    if hasattr(ctx, "_cli_type") and not getattr(ctx, "_cli_type_explicit", False):
        return None
    raw_cli_type = getattr(ctx, "_cli_type", None)
    if raw_cli_type is not None:
        return raw_cli_type
    return getattr(ctx, "cli_type", None)


def _shell_join(words: list[str]) -> str:
    """shlex.join, except words that must still expand the way the user meant.

    shlex.join single-quotes `$work`, so `rm -rf "$work"` was answered with
    `trash '$work'`, a file literally named $work (2026-11-06). shlex has
    already dropped the original quotes, so a word with `$` is double-quoted
    to keep a variable a variable; a literal `'$x'` operand is the one case
    this misreads, and deleting a file named `$x` is rarer than deleting what
    `$x` names. A word with `$(` or a backtick stays single-quoted: that
    would *run* something, never the case for a file the user named. A
    leading `~/` stays bare so it still names the home directory.
    """

    def quote(word: str) -> str:
        if word == "~":
            return "~"
        if word.startswith("~/"):
            return "~/" + quote(word[2:]) if word[2:] else "~/"
        if "$(" in word or "`" in word:
            return shlex.quote(word)
        if "$" in word:
            return '"' + re.sub(r'(["\\])', r"\\\1", word) + '"'
        return shlex.quote(word)

    return " ".join(quote(word) for word in words)


# ============================================================================
# FILE POLICY PLUGIN (DRY Factory Pattern)
# ============================================================================


def _make_policy_handler(policy_name: str):
    """
    Factory: Generate policy handler for given policy name.

    Args:
        policy_name: One of "ALLOW", "JUSTIFY", "SEARCH"

    Returns:
        Callable: Handler function that sets policy and returns status message
    """

    def handler(ctx: EventContext) -> str:
        ctx.file_policy = policy_name  # Magic: auto-persists!
        name, desc = CONFIG["policies"][policy_name]
        return f"✅ AutoFile policy: {name}\n\n{desc}"

    return handler


# Internal ids that CONFIG["command_mappings"] values name. They are NOT
# registered as prompt aliases: the matcher accepts any prompt that starts
# with an alias plus a space, so "stop using sed" ran /ar:stop and "activate
# the venv" started autorun. _register_command_mappings resolves them.
_INTERNAL_COMMANDS: Dict[str, Callable] = {}

# One handler per policy, reached through `/ar:file <word>` (and any spelling
# a user maps to the id in autorun.config.json).
for policy in CONFIG["policies"]:
    _INTERNAL_COMMANDS[policy] = _make_policy_handler(policy)

# `/ar:file <word>`: the advertised words, plus `search` (the command line's
# older word) and `find` (the older slash name) for the strictest policy.
_FILE_POLICY_BY_WORD = {
    **{word: policy for policy, word in CONFIG["file_policy_words"].items()},
    "search": "SEARCH",
    "find": "SEARCH",
}


@app.command("/ar:file")
def handle_file_policy(ctx: EventContext) -> str:
    """Set this session's new-file policy: allow, justify or existing-only."""
    words = _command_line_arguments(ctx).split()
    policy = _FILE_POLICY_BY_WORD.get(words[0].lower()) if words else None
    if policy is None:
        usage = format_command_for_cli("/ar:file allow|justify|existing-only", ctx.cli_type)
        return f"❌ Usage: {usage}"
    return _INTERNAL_COMMANDS[policy](ctx)


@app.command("/ar:status")
def handle_status(ctx: EventContext) -> str:
    """
    Unified status: Shows file policy + session/global blocks and allows.
    """
    lines = []

    # File policy status
    current_policy = ctx.file_policy
    name, desc = CONFIG["policies"].get(current_policy, ("unknown", ""))
    lines.append(f"✅ AutoFile policy: {name}\n\n{desc}\n")

    # Block/Allow status — loop over scopes, DRY via _format_pattern_list
    control_lines = []
    for scope in ("session", "global"):
        accessor = ScopeAccessor(ctx, scope)
        scope_title = scope.title()
        section = _format_pattern_list(accessor.get(), f"{scope_title} blocks", "🚫") + _format_pattern_list(
            accessor.get_allowed(), f"{scope_title} allows", "✅", show_scope=True
        )
        if section:
            if control_lines:
                control_lines.append("")
            control_lines.extend(section)

    if control_lines:
        lines.append("\n📊 Command Control Status\n")
        lines.extend(control_lines)

    lines.append(task_pause_status(ctx))
    return "\n".join(lines)


@app.on("PreToolUse")
def enforce_file_policy(ctx: EventContext) -> Optional[Dict]:
    """Enforce file creation policy on Write tool."""
    if ctx.tool_name not in WRITE_TOOLS:
        return None

    policy = ctx.file_policy  # Magic: auto-loads from Shelve!

    if policy == "ALLOW":
        return None

    if policy == "SEARCH":
        if ctx.file_exists:
            return None
        return ctx.deny(format_suggestion(CONFIG["policy_blocked"]["SEARCH"], ctx.cli_type))

    if policy == "JUSTIFY":
        if ctx.file_exists or _context_has_justification(ctx):
            return None
        return ctx.deny(format_suggestion(CONFIG["policy_blocked"]["JUSTIFY"], ctx.cli_type))

    return None


_JUSTIFICATION_TAG = re.compile(r"<AUTOFILE_JUSTIFICATION>(.*?)</AUTOFILE_JUSTIFICATION>", re.DOTALL | re.IGNORECASE)


def has_valid_justification(*texts: str) -> bool:
    """Whether any <AUTOFILE_JUSTIFICATION> tag in ``texts`` gives a real reason.

    Every tag is checked, not just the first. Empty tags and autorun's own
    example text (the policy description and the JUSTIFY deny message, which
    come back in transcripts as tool results) are not reasons.
    """
    guidance = (CONFIG["policies"]["JUSTIFY"][1], CONFIG["policy_blocked"]["JUSTIFY"])
    placeholders = {"", "reason"} | {m.strip().lower() for g in guidance for m in _JUSTIFICATION_TAG.findall(g)}
    return any(
        m.strip().lower() not in placeholders for text in texts if text for m in _JUSTIFICATION_TAG.findall(text)
    )


def _context_has_justification(ctx: EventContext) -> bool:
    """Read the justification from what this harness actually sends.

    Pi sends the recent transcript inline; Claude, Codex and the Gemini family
    send transcript_path, where only the current turn's assistant text counts;
    a Stop-style payload may carry last_assistant_message.
    """
    return has_valid_justification(
        ctx.transcript.text,
        ctx.last_assistant_message,
        current_turn_assistant_text(ctx.transcript_path),
    )


@app.on("PreToolUse")
def gate_exit_plan_mode(ctx: EventContext) -> Optional[Dict]:
    """Only allow ExitPlanMode after planning Stage 3 is complete (when autorun active)."""
    if ctx.tool_name not in PLAN_TOOLS:
        return None

    # REGRESSION PROTECTION: Only gate when autorun is active
    # If autorun NOT active (normal /ar:plannew without /ar:go), allow ExitPlanMode as before
    if not ctx.autorun_active:
        return None  # No gating - existing behavior preserved

    # When autorun IS active, check BOTH transcript AND current stage
    # Bug #9 Fix: Verify we're actually in Stage 3, not just that string appears in transcript
    # from previous session or user input
    transcript = ctx.transcript.text
    stage = ctx.autorun_stage

    # First check: Stage 3 message must be in transcript
    if CONFIG["stage3_message"] not in transcript:
        return ctx.deny(
            f"Cannot exit plan mode yet. Complete plan verification first.\n\n"
            f"Current requirement: Output **{CONFIG['stage3_message']}** when Stage 3 is complete.\n\n"
            f"Continue with plan verification using the three-stage system:\n"
            f"1. Stage 1: {CONFIG['stage1_instruction']}\n"
            f"2. Stage 2: {CONFIG['stage2_instruction']}\n"
            f"3. Stage 3: {CONFIG['stage3_instruction']}"
        )

    # Second check: Current autorun session must have actually completed Stage 2
    # STAGE_2_COMPLETED means AI output stage2_message and countdown is complete
    if stage != EventContext.STAGE_2_COMPLETED:
        return ctx.deny(
            f"Stage 3 not reached in current autorun session.\n\n"
            f"Current stage: {stage} (expected: {EventContext.STAGE_2_COMPLETED})\n\n"
            f"The stage3_message was found in transcript, but current session hasn't progressed to Stage 3.\n"
            f"Complete Stage 1 and Stage 2 in this session before exiting plan mode."
        )

    return None  # Allow ExitPlanMode - both checks pass


# ============================================================================
# COMMAND BLOCKING PLUGIN (DRY Mega-Factory + Security)
# ============================================================================


def _is_safe_regex(pattern: str, max_len: int = 200) -> bool:
    """
    Validate regex for ReDoS protection.

    Args:
        pattern: Regex pattern to validate
        max_len: Maximum allowed pattern length

    Returns:
        bool: True if pattern is safe, False if potentially dangerous
    """
    if len(pattern) > max_len:
        return False

    # Detect nested quantifiers (catastrophic backtracking). `((a+))+b`
    # backtracks exponentially and matches only the last two shapes.
    dangerous = [
        r"\([^)]*[+*?]\)[+*?]",  # (x+)+, (x*)+
        r"\([^)]*[+*?]\)\{",  # (x+){n}
        r"\[[^\]]*\][+*?][+*?]",  # [abc]+*
        r"[+*?]\{[0-9,]+\}[+*?]",  # a+{2,}+
        r"\)\)+[+*?]",  # ((x))+
        r"\([^)]*\([^)]*[+*?]\)",  # ((x+))
    ]
    for d in dangerous:
        if re.search(d, pattern):
            return False

    try:
        re.compile(pattern)
        return True
    except re.error:
        return False


@lru_cache(maxsize=128)
def _compile_pattern(pattern: str, ptype: str):
    """
    Compile and cache regex patterns with security validation.

    Args:
        pattern: Pattern string to compile
        ptype: Pattern type ("literal", "regex", "glob")

    Returns:
        Compiled regex Pattern for "regex" type, or original string

    Raises:
        ValueError: If regex is unsafe (ReDoS) or invalid - NOT cached
    """
    if ptype == "regex":
        try:
            compiled = re.compile(pattern)
        except re.error as e:
            raise ValueError(f"Invalid regex: {e}")
        if not _is_safe_regex(pattern):
            raise ValueError(f"Unsafe regex (ReDoS): {pattern[:PATTERN_DISPLAY_MAX_LEN]}")
        return compiled
    return pattern


_PATH_SEPARATORS = re.compile(r"[\\/]+")


def _match(cmd: str, pattern: str, ptype: str = "literal", *, path: bool = False) -> bool:
    """
    Unified pattern matching with security.

    Args:
        cmd: Command string (or, with ``path``, a file path) to match against
        pattern: Pattern to match
        ptype: Pattern type - "literal", "regex", or "glob"
        path: ``cmd`` is a file path, not shell. A literal then matches
            trailing path components (`Cargo.toml`, `config/prod.yaml`) under
            either separator; the shell parser read `My Project/Cargo.toml` as
            the command `My` and dropped Windows backslashes.

    Returns:
        bool: True if pattern matches command
    """
    if not cmd or not pattern:
        return False

    if ptype == "literal" and path:
        wanted = [part for part in _PATH_SEPARATORS.split(pattern) if part]
        parts = [part for part in _PATH_SEPARATORS.split(cmd) if part]
        return bool(wanted) and parts[-len(wanted):] == wanted

    if ptype == "literal":
        return command_matches_pattern(cmd, pattern)

    if ptype == "regex":
        try:
            compiled = _compile_pattern(pattern, "regex")
            return bool(compiled.search(cmd))
        except ValueError:
            # Unsafe/invalid regex - fallback to literal (not cached)
            return pattern in cmd

    if ptype == "glob":
        return fnmatch.fnmatch(cmd, pattern)

    return False


_MAX_PATTERN_LENGTH = 10 * 1024  # 10KB limit


def _split_command_args(args: str) -> list[str]:
    """Split command-control arguments with shell-style quoting support."""
    try:
        return shlex.split(args)
    except ValueError:
        return args.split()


def _auto_detect_regex(pattern: str, ptype: str) -> tuple[str, str]:
    """Preserve /regex/ shorthand detection for parsed command patterns."""
    if ptype == "literal" and pattern.startswith("/") and pattern.endswith("/") and len(pattern) > 2:
        if any(c in pattern[1:-1] for c in r"[]{}()*+?|^$.\ "):
            return pattern[1:-1], "regex"
    return pattern, ptype


_QUOTES = ("'", '"')


def _typed_pattern_unit(args: str) -> tuple[str, str, str] | None:
    """A regex:/glob:/ `/re/` pattern taken verbatim, as (pattern, ptype, rest).

    shlex treats backslashes as shell escapes, so `terraform\\s+destroy` was
    stored as `terraforms+destroy`; typed patterns never go through it. A
    pattern containing spaces is quoted, and only the quotes come off. None
    for a literal pattern. An invalid or unsafe regex raises ValueError here,
    at creation, rather than degrading to a substring match at every check.
    """
    quote = args[0] if args[:1] in _QUOTES else ""
    body = args[1:] if quote else args
    ptype = "literal"
    for prefix in ("regex:", "glob:"):
        if body.startswith(prefix):
            ptype, body = prefix[:-1], body[len(prefix):]
            break
    if quote:
        end = body.find(quote)
        if end < 0:
            return None
        pattern, rest = body[:end], body[end + 1:]
    else:
        parts = body.split(None, 1)
        if not parts:
            raise ValueError("No pattern provided")
        pattern, rest = parts[0], parts[1] if len(parts) > 1 else ""
    if ptype == "literal":
        pattern, ptype = _auto_detect_regex(pattern, ptype)
        if ptype == "literal":
            return None
    if not pattern:
        raise ValueError("No pattern provided")
    if ptype == "regex":
        try:
            _compile_pattern(pattern, "regex")
        except ValueError as exc:
            raise ValueError(f"{exc}; nothing was changed") from None
    return pattern, ptype, rest.strip()


def _fully_quoted_words(text: str, words: list[str]) -> set[int]:
    """Return positions of fully quoted words only when both shlex splits agree."""
    try:
        raw = shlex.split(text, posix=False)
        # Equal lengths alone don't guarantee token alignment around escapes.
        if len(raw) != len(words) or any(shlex.split(token) != [word] for token, word in zip(raw, words)):
            return set()
    except ValueError:
        return set()
    return {i for i, token in enumerate(raw) if len(token) >= 2 and token[0] in _QUOTES and token[-1] == token[0]}


def _parse_pattern(
    args: str, *, scope: bool, extra_patterns: list[str] | None = None
) -> tuple[str, list[str], str]:
    """The one /ar:no and /ar:ok pattern grammar: (pattern, rest, pattern_type).

    A quoted, regex:, glob: or /re/ first unit is the whole pattern and the
    words after it are the rest. Otherwise every word is the pattern, so
    `/ar:no git push` blocks, and revokes, exactly what `/ar:ok git push`
    allows. With ``scope`` (/ar:ok) the rest is the count/duration/perm words
    before or after the pattern, and any other word is an error rather than a
    guess. Quote a literal that ends in a scope-looking word (/ar:ok "sleep 5").
    When the caller passes ``extra_patterns``, a later word written inside
    quotes that is not a scope word is appended to it as one more literal
    pattern (/ar:ok 'git push' 'gh pr create' 1h); without quotes it stays the
    error, so a stray word never becomes an allow.
    """
    args = args.strip()
    if not args:
        raise ValueError("No pattern provided")
    # Keep the raw argument cap; no individual parsed pattern can exceed it.
    if len(args) > _MAX_PATTERN_LENGTH:
        raise ValueError(f"Pattern too long (max {_MAX_PATTERN_LENGTH})")

    leading: list[str] = []
    while scope and (head := args.split(None, 1)) and looks_like_scope(head[0]):
        leading.append(head[0])
        args = head[1] if len(head) > 1 else ""

    typed = _typed_pattern_unit(args) if args else None
    rest_text, offset = "", 0
    if typed:
        pattern, ptype, rest_text = typed
        rest = _split_command_args(rest_text)
    else:
        parts = _split_command_args(args)
        if not parts:
            raise ValueError("No pattern provided")
        ptype = "literal"
        if args[:1] in _QUOTES:
            pattern, rest = parts[0], parts[1:]
            rest_text, offset = args, 1
        else:
            rest = []
            while scope and len(parts) > 1 and looks_like_scope(parts[-1]):
                rest.insert(0, parts.pop())
            pattern = " ".join(parts)
    if not pattern:
        raise ValueError("No pattern provided")
    if scope:
        scopes, stray, extras = [], [], []
        quoted = (
            _fully_quoted_words(rest_text, [pattern, *rest] if offset else rest)
            if extra_patterns is not None and any(not looks_like_scope(word) for word in rest)
            else set()
        )
        for i, token in enumerate(rest, start=offset):
            if looks_like_scope(token):
                scopes.append(token)
            elif i in quoted and not token.startswith(("regex:", "glob:")) and _auto_detect_regex(token, "literal")[1] == "literal":
                extras.append(token)
            else:
                stray.append(token)
        if stray:
            raise ValueError(
                f"unexpected {' '.join(stray)!r} after the pattern {pattern!r}; quote the whole "
                "pattern, and put only a count, duration or perm after it"
            )
        if extra_patterns is not None:
            if "" in extras:
                raise ValueError("No pattern provided")
            extra_patterns.extend(extras)
        rest = leading + scopes
    return pattern, rest, ptype


def _parse_args(args: str) -> tuple:
    """/ar:no arguments: (pattern, description or None, pattern_type).

    A description needs a quoted or typed pattern: /ar:no "rm" use trash.
    """
    pattern, rest, ptype = _parse_pattern(args, scope=False)
    return pattern, " ".join(rest) or None, ptype


def _parse_allow_args(args: str, *, extra_patterns: list[str] | None = None) -> tuple:
    """/ar:ok arguments: (first pattern, scope words or None, pattern_type).

    Scope may come before or after the pattern. Append any additional literal
    patterns to ``extra_patterns`` if provided.
    """
    pattern, rest, ptype = _parse_pattern(args, scope=True, extra_patterns=extra_patterns)
    return pattern, " ".join(rest) or None, ptype


def _get_suggestion(pattern: str) -> str:
    """Suggestion of the default integration for exactly this pattern (its key
    or one of its listed patterns), else a generic one. Substring matching
    gave `/ar:no format` the rm/trash advice."""
    for k, v in default_integrations().items():
        if (pattern == k or pattern in v.get("patterns", ())) and v.get("suggestion"):
            return v["suggestion"]
    return f"Blocked: {pattern}\n\nTo allow (default 1 use): /ar:ok {pattern}\nScope: [N|5m|permanent] (default 1 use)"


def _format_pattern_list(patterns: list, label: str, icon: str, show_scope: bool = False) -> list:
    """Format a list of pattern dicts into display lines.

    Args:
        patterns: List of dicts with 'pattern' and optional 'pattern_type' keys.
        label:    Section label, e.g. "Session blocks".
        icon:     Emoji prefix for the header line, e.g. "🚫" or "✅".
        show_scope: If True, show ScopedAllow status_label for allow entries.

    Returns:
        Empty list when patterns is empty; otherwise [header_line, *item_lines].
    """
    if not patterns:
        return []
    lines = [f"{icon} {label} ({len(patterns)}):"]
    for p in patterns:
        ptype = f" ({p.get('pattern_type', 'literal')})" if p.get("pattern_type") != "literal" else ""
        scope_info = ""
        if show_scope:
            sa = ScopedAllow.from_dict(p)
            scope_info = f" ({sa.status_label()})"
        lines.append(f"  • {p['pattern']}{ptype}{scope_info}")
    return lines


# === DRY SCOPE ACCESSOR (eliminates session vs global duplication) ===
class ScopeAccessor:
    """
    DRY: Unified accessor for session and global state.
    Replaces duplicate if/else blocks with single pattern.
    """

    def __init__(self, ctx: EventContext, scope: str):
        self.ctx = ctx
        self.scope = scope
        self._blocked_key = "session_blocked_patterns" if scope == "session" else "global_blocked_patterns"
        self._allowed_key = "session_allowed_patterns" if scope == "session" else "global_allowed_patterns"

    def get(self) -> list:
        """Get blocked patterns."""
        session_id = None if self.scope == "session" else "__global__"
        return list(self.ctx.state_get(self._blocked_key, [], session_id=session_id) or [])

    def set(self, blocks: list):
        """Set blocked patterns."""
        session_id = None if self.scope == "session" else "__global__"
        self.ctx.state_set(self._blocked_key, blocks, session_id=session_id)

    def get_allowed(self) -> list:
        """Get allowed patterns."""
        session_id = None if self.scope == "session" else "__global__"
        return list(self.ctx.state_get(self._allowed_key, [], session_id=session_id) or [])

    def set_allowed(self, allows: list):
        """Set allowed patterns."""
        session_id = None if self.scope == "session" else "__global__"
        self.ctx.state_set(self._allowed_key, allows, session_id=session_id)

    def update(self, edit: Callable[[list], list]) -> list:
        """Rewrite the blocked list under the state lock (never from a stale read)."""
        return self._update(self._blocked_key, edit)

    def update_allowed(self, edit: Callable[[list], list]) -> list:
        """Rewrite the allowed list under the state lock.

        A list read earlier and written back with set_allowed() erases any
        claim made in between, handing a spent one-use grant its use back.
        """
        return self._update(self._allowed_key, edit)

    def _update(self, key: str, edit: Callable[[list], list]) -> list:
        session_id = None if self.scope == "session" else "__global__"
        return self.ctx.state_update(key, lambda current: edit(list(current or [])), [], session_id=session_id)

    def claim_allowed(self, allow: ScopedAllow, call_id: str) -> "ScopedAllow | None":
        """Spend one use of ``allow``, deciding inside the state lock.

        Returns the consumed grant, or ``None`` when the grant was exhausted
        between the caller's read and this transaction — the caller must then
        fall through to the block tiers instead of allowing.

        The whole read-validate-decrement-write sequence lives in this callback
        because ``state_update`` holds both the in-process lock and the
        cross-process state lock across it. Computing ``consume()`` outside and
        passing the finished dictionary in made only the *write* atomic: two
        concurrent calls both read ``remaining_uses=1``, both computed ``0``,
        both were allowed, and the second write stored the same ``0`` the first
        had. ``/ar:ok rm 1`` bought two commands. The same-command replay that
        ``_PARALLEL_GRACE_SECONDS`` absorbs is unaffected — ``consume`` still
        refreshes rather than decrements for a matching ``call_id`` — it is
        *distinct* calls that were never counted as separate claims.

        The entry is found by ``(pattern, pattern_type)`` rather than by list
        position: lazy cleanup in another process can drop an expired entry and
        shift every index after it, and two entries with the same pattern and
        type are interchangeable for this decision anyway.
        """
        session_id = None if self.scope == "session" else "__global__"
        identity = (allow.pattern, allow.pattern_type)
        claimed: list[ScopedAllow] = []

        def claim(current):
            allows = list(current or [])
            for position, entry in enumerate(allows):
                fresh = ScopedAllow.from_dict(entry)
                if (fresh.pattern, fresh.pattern_type) != identity:
                    continue
                if not fresh.is_valid(call_id):
                    continue
                consumed = fresh.consume(call_id)
                allows[position] = consumed.to_dict()
                claimed.append(consumed)
                break
            return allows

        self.ctx.state_update(
            self._allowed_key,
            claim,
            [],
            session_id=session_id,
        )
        return claimed[0] if claimed else None


def _command_line_arguments(ctx: EventContext) -> str:
    """Arguments typed on the command's own line, for structured commands.

    The one first-line rule for /ar:ok, /ar:no and their siblings, /ar:task
    and /ar:cache. Codex sends the whole prompt body on UserPromptSubmit, so
    "ar:ok git push" followed by instructions once allowed the whole body, and
    "ar:task resume" followed by "thanks" was refused for taking values. Prose
    commands (/ar:go, /ar:plannew) keep reading ctx.command_arguments, which is the
    whole tail. This reads the activation prompt instead of command_arguments
    because core lstrips the tail, so "/ar:task\\nthanks" arrives as "thanks",
    and because handlers called straight from tests have only a prompt.
    """
    line = first_non_empty_line(ctx.activation_prompt or ctx.prompt or "")
    parts = line.split(maxsplit=1)
    return parts[1] if len(parts) > 1 else ""


# MEGA DRY: Single factory for ALL block operations
def _make_block_op(op: str):
    """
    Factory: Generate block operation handler.

    Args:
        op: "block", "allow" or "clear"; the session rules unless the first
            argument is `--global`

    Returns:
        Callable: Handler function for the operation
    """

    def handler(ctx: EventContext) -> str:
        # A scope pattern stops at the line the command was typed on
        # (test_codex_native_multiline_ar_ok_uses_only_first_line).
        args = _command_line_arguments(ctx)
        # `--global` as the first argument selects the global rules:
        # `/ar:ok --global 'git push'`, `/ar:clear --global`.
        rule_scope = "session"
        words = args.split(maxsplit=1)
        if words and words[0] == "--global":
            rule_scope, args = "global", (words[1] if len(words) > 1 else "")
        flag = " --global" if rule_scope == "global" else ""

        accessor = ScopeAccessor(ctx, rule_scope)

        if op == "block":
            if not args:
                usage = format_command_for_cli(f"/ar:no{flag} <pattern>", ctx.cli_type)
                quoted = format_command_for_cli(f"/ar:no{flag} '<pattern>' [description]", ctx.cli_type)
                return f"❌ Usage: {usage}, or {quoted}"
            try:
                pattern, desc, ptype = _parse_args(args)
            except ValueError as e:
                return f"❌ Error: {e}"

            # Remove from allows first (so /ar:no is the true inverse of /ar:ok)
            accessor.update_allowed(lambda allows: [a for a in allows if a["pattern"] != pattern])
            block = {"pattern": pattern, "suggestion": desc or _get_suggestion(pattern), "pattern_type": ptype}
            accessor.update(lambda current: current + [block])
            return f"✅ Blocked ({rule_scope}): {pattern}"

        if op == "allow":
            if not args:
                usage = format_command_for_cli(
                    f"/ar:ok{flag} <pattern> ['<literal>' ...] [count] [duration] [permanent|perm|p]",
                    ctx.cli_type,
                )
                return f"❌ Usage: {usage}"
            extras: list[str] = []
            try:
                pattern, desc, ptype = _parse_allow_args(args, extra_patterns=extras)
                ttl, uses, explicit_permanent = parse_scope_args(desc)
            except ValueError as e:
                return f"❌ Error: {e}"

            if not extras and ptype == "literal" and pattern == "cache" and "cache" in args.split():
                # `/ar:ok cache` is `/ar:cache ok`: pass the held prompt (same count,
                # duration and perm words). Quote it, `/ar:ok 'cache'`, to allow a
                # shell command that is literally named cache.
                if rule_scope == "global":
                    return _run_cache_command(ctx, f"global ok {desc or ''}")
                return _cache_ok_sends_held_prompt(ctx, f"ok {desc or ''}".strip())

            default_scope = not explicit_permanent and ttl is None and uses is None
            if default_scope:
                uses = 1  # Safe default: one user-visible command
            grace_seconds = (
                float(
                    CONFIG.get(
                        "codex_transcript_allow_grace_seconds",
                        CODEX_TRANSCRIPT_ALLOW_GRACE_SECONDS,
                    )
                )
                if default_scope and platform_for(ctx.cli_type).policy_commands_arrive_in_transcript
                else None
            )
            grants, labels = [], []
            granted_at = time.time()
            # One grant per pattern text: the first spelling in the command wins.
            patterns = {pattern: ptype, **{extra: "literal" for extra in extras if extra != pattern}}
            for text, pattern_type in patterns.items():
                sa = ScopedAllow(
                    pattern=text,
                    pattern_type=pattern_type,
                    granted_at=granted_at,
                    ttl_seconds=ttl,
                    remaining_uses=uses,
                    grace_seconds=grace_seconds,
                )
                grants.append(sa.to_dict())
                labels.append(f"'{text}' ({sa.status_label()})")
            # Replace existing entries for the same pattern text (update scope).
            accessor.update_allowed(lambda allows: [a for a in allows if a["pattern"] not in patterns] + grants)
            return "✅ Allowed: " + ", ".join(labels)

        if op == "clear":
            accessor.set([])
            accessor.set_allowed([])
            return f"✅ Cleared {rule_scope} blocks and allows"

        return ""

    return handler


# DRY: Data-driven registration
_BLOCK_COMMANDS = [
    ("/ar:no", "block"),
    ("/ar:ok", "allow"),
    ("/ar:clear", "clear"),
]

for cmd, op in _BLOCK_COMMANDS:
    app.command(cmd)(_make_block_op(op))


@app.on("PreToolUse")
def deny_model_launch_of_user_only_command(ctx: EventContext) -> Optional[Dict]:
    """A model launching a guarded command as a skill is told only the user can.

    The launch grants nothing either way (no prompt event runs the handler),
    but the command document says the hook processes it, so the model read a
    launch as a grant. The skill and its arguments are matched like a typed
    prompt, so ``ar:tasks`` with ``pause`` is denied and with ``status`` is
    not. A tool call is never the user's, so no author check is needed.
    """
    skill_tool = platform_for(ctx.cli_type).tool_names.get("skill")
    if not skill_tool or ctx.tool_name != skill_tool:
        return None
    skill = str(ctx.tool_input.get("skill") or "").strip()
    arguments = str(ctx.tool_input.get("args") or "").strip()
    match = app._find_command(f"{skill} {arguments}".strip(), ctx.cli_type)
    command = app.user_only_command(match) if match else None
    return ctx.deny(user_only_refusal(command, ctx.cli_type)) if command else None


_TRANSCRIPT_POLICY_COMMANDS = frozenset(
    {
        "/ar:ok",
        "/ar:no",
        "/ar:clear",
        "/ar:task",
        "/ar:tasks",
        "/ar:git-commit-reminder",
    }
)
_TRANSCRIPT_POLICY_COMMAND_MARKERS_KEY = "processed_transcript_policy_commands"
_TRANSCRIPT_POLICY_COMMAND_MARKER_LIMIT = 200


def _claim_transcript_policy_command(ctx: EventContext, marker: str) -> bool:
    """Atomically mark one transcript command as processed for this session."""
    claimed = False

    def claim(current):
        nonlocal claimed
        markers = list(current or [])
        if marker not in markers:
            claimed = True
            return [*markers, marker][-_TRANSCRIPT_POLICY_COMMAND_MARKER_LIMIT:]
        return markers

    try:
        ctx.state_update(_TRANSCRIPT_POLICY_COMMAND_MARKERS_KEY, claim, [])
        return claimed
    except SessionStateError:
        raise
    except Exception as exc:
        logger.warning(f"Transcript policy command marker failed closed: {exc}")
        return False


def _transcript_policy_context(ctx: EventContext, prompt: str) -> EventContext:
    """Project one hook request into a prompt-command context without losing facts.

    Codex transcript fallback changes only the event and prompt. Capability,
    agent identity, request mode, lifecycle metadata, state backend, deadline,
    and response route remain properties of the same request. Keeping this copy
    in one constructor prevents a newly capability-gated command from silently
    reverting to an unknown main-session context on this secondary entry path.
    """
    return EventContext(
        session_id=ctx.session_id,
        event="UserPromptSubmit",
        prompt=prompt,
        cli_type=ctx.cli_type,
        cwd=ctx.cwd,
        deadline_monotonic=ctx.deadline_monotonic,
        permission_mode=ctx.permission_mode,
        source=ctx.source,
        agent_id=ctx.agent_id,
        agent_type=ctx.agent_type,
        prompt_author=ctx.prompt_author,
        active_tools=ctx.active_tools,
        transcript_path=ctx.transcript_path,
        agent_transcript_path=ctx.agent_transcript_path,
        last_response_usage=ctx.last_response_usage,
        stop_hook_active=ctx.stop_hook_active,
        last_assistant_message=ctx.last_assistant_message,
        background_tasks=list(ctx.background_tasks),
        session_crons=list(ctx.session_crons),
        session_identity_authority=ctx.session_identity_authority,
        server_url=ctx.server_url,
        harness_pid=ctx.harness_pid,
        harness_started_at_units=ctx.harness_started_at_units,
        store=getattr(ctx, "_store", None),
    )


def _apply_pending_transcript_policy_command(ctx: EventContext) -> str | None:
    """Process one exact autorun policy command from Codex transcripts.

    Some Codex API-backed sessions deliver PreToolUse hooks with a transcript
    path but skip UserPromptSubmit hooks. This bridges only explicit autorun
    policy commands such as ``ar:ok 'git push'`` and routes them through the
    same registered handlers as native prompt hooks.
    """
    if not platform_for(ctx.cli_type).policy_commands_arrive_in_transcript:
        return None

    command = latest_transcript_command(
        ctx.transcript_path,
        cli_type=ctx.cli_type,
        command_names=_TRANSCRIPT_POLICY_COMMANDS,
    )
    if command is None:
        return None

    match = app._find_command(command.canonical_prompt, ctx.cli_type)
    if match is None or match.alias not in _TRANSCRIPT_POLICY_COMMANDS:
        return None

    if not _claim_transcript_policy_command(ctx, command.marker):
        return None

    fallback_ctx = _transcript_policy_context(ctx, command.prompt)
    # The record carries no mark of who wrote it, so the author is what the
    # request says: a subagent's session is refused like its prompts are.
    refusal = app.refuse_unless_user(fallback_ctx, match)
    if refusal is not None:
        return refusal
    # Same preparation dispatch does. Every command this path can replay reads
    # activation_prompt today, so setting only that worked; it would stop
    # working silently the first time one of them reads command_arguments
    # instead, and /ar:task already takes a subcommand.
    apply_command_match(fallback_ctx, match)
    try:
        result = match.handler(fallback_ctx)
    except SessionStateError:
        ctx.state_update(
            _TRANSCRIPT_POLICY_COMMAND_MARKERS_KEY,
            lambda markers: [value for value in (markers or []) if value != command.marker],
            [],
        )
        raise
    except Exception as exc:
        logger.warning(f"Transcript policy command handler failed closed: {exc}")
        return None

    if isinstance(result, CommandReply):
        result = result.shown  # the prompt has already reached the model
    logger.info(f"Applied Codex transcript policy command {match.alias}: {result}")
    return result


def _format_transcript_policy_notice(result: str | None) -> str | None:
    """Return a Codex-visible notice for transcript fallback command results."""
    if not result:
        return None
    return f"Autorun processed latest Codex command: {result}"


def _prepend_transcript_policy_notice(
    notice: str | None,
    message: str,
    *,
    separator: str = "\n",
) -> str:
    """Preserve the main safety message while surfacing transcript fallback status."""
    if not notice:
        return message
    if not message:
        return notice
    return f"{notice}{separator}{message}"


def _help_entries() -> tuple[CommandEntry, ...]:
    """Read the shipped command documents, or nothing if they are unreachable.

    A wheel install ships `src/autorun` without the `commands/` directory, so
    help degrades to the registry list instead of failing.
    """
    try:
        from .resources import get_commands_dir

        return command_help_inventory(get_commands_dir())
    except Exception as exc:  # unreadable or absent command documents
        logger.warning(f"Command help falling back to the registry: {exc}")
        return ()


def _help_skills() -> dict[str, dict[str, str]]:
    """Installed skills, or nothing if the packaged skills are unreachable."""
    try:
        from .command_docs import skill_docs_inventory
        from .resources import get_skills_dir

        return skill_docs_inventory(get_skills_dir())
    except Exception as exc:  # unreadable or absent skill directory
        logger.warning(f"Command help omitting skills: {exc}")
        return {}


def _render_skill_list(skills: dict[str, dict[str, str]], cli_type: str | None) -> list[str]:
    """Skills are invoked in the harness's own way, not as autorun commands."""
    if not skills:
        return []
    invocation = platform_for(cli_type).skill_invocation_format
    spellings = {name: invocation.format(name=name) for name in skills}
    width = max(len(spelling) for spelling in spellings.values())
    lines = ["\nSkills this harness loads:"]
    lines.extend(
        f"  {spellings[name]:<{width}}  {textwrap.shorten(skill['description'], width=96, placeholder=' …')}"
        for name, skill in sorted(skills.items())
    )
    return lines


def _help_line(entry: CommandEntry, width: int) -> str:
    spelling = f"/ar:{entry.name}"
    also = ", ".join(f"/ar:{alias}" for alias in entry.aliases)
    # A paragraph-long description would push every other command off screen;
    # `/ar:help <command>` still shows it whole.
    summary = textwrap.shorten(entry.description, width=96, placeholder=" …")
    line = f"  {spelling:<{width}}  {summary}"
    return f"{line} (also {also})" if also else line


def _render_command_list(entries: tuple[CommandEntry, ...]) -> list[str]:
    """Group by who answers: autorun itself, or the model reading the document."""
    width = max((len(entry.name) + 4 for entry in entries), default=0)
    sections = (
        ("Commands autorun runs for you", [e for e in entries if e.dispatches]),
        ("Guides the model reads", [e for e in entries if not e.dispatches]),
    )
    lines: list[str] = []
    for title, group in sections:
        if not group:
            continue
        lines.append(f"\n{title}:")
        lines.extend(_help_line(entry, width) for entry in group)
    return lines


def _render_one_command(entry: CommandEntry) -> list[str]:
    lines = [f"\n/ar:{entry.name} — {entry.description}"]
    if entry.argument_hint:
        lines.append(f"  arguments: {entry.argument_hint}")
    if entry.aliases:
        lines.append("  also: " + ", ".join(f"/ar:{alias}" for alias in entry.aliases))
    lines.append(
        "  autorun answers this one directly."
        if entry.dispatches
        else "  the model follows this document."
    )
    return lines


@app.command("/ar:help", "ar", "/ar", "ar:")
def handle_help(ctx: EventContext) -> str:
    """List every autorun command in the spelling this harness understands.

    Bare `ar`, `/ar`, and `ar:` land here too: someone who cannot remember a
    command types the shortest thing they can, and an unanswered guess is a
    worse outcome than a list. Cost is O(D) document reads on explicit
    invocation; nothing here runs on a hook path.
    """
    entries = _help_entries()
    skills = _help_skills()
    # The matcher owns the tail. Turning that tail into a command name is
    # help's own job: someone asking about /ar:go is as likely to type the
    # prefix as not, and only help has to accept both.
    requested = ctx.command_arguments.strip().lstrip("/").removeprefix("ar:").strip()

    lines = [f"autorun commands — {platform_for(ctx.cli_type).command_invocation_hint}"]
    if not entries:
        lines.append("\nCommand documents are not installed beside this autorun package.")
        lines.append("Registered commands: " + ", ".join(sorted(app.command_handlers)))
        return format_commands_for_cli("\n".join(lines), ctx.cli_type)

    if requested:
        match = next((entry for entry in entries if requested in entry.spellings), None)
        if match is not None:
            lines.extend(_render_one_command(match))
            return format_commands_for_cli("\n".join(lines), ctx.cli_type)
        if requested in skills:
            invocation = platform_for(ctx.cli_type).skill_invocation_format.format(name=requested)
            lines.append(f"\n{invocation} — {skills[requested]['description']}")
            return format_commands_for_cli("\n".join(lines), ctx.cli_type)
        lines.append(f"\nNo command named {requested!r}. The full list:")

    lines.extend(_render_command_list(entries))
    lines.extend(_render_skill_list(skills, ctx.cli_type))
    lines.append("\n/ar:help <command> for its arguments.")
    return format_commands_for_cli("\n".join(lines), ctx.cli_type)


_OPENCODE_ATTACHMENT_KEY = "opencode_attachment"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def _loopback_server_url(server_url: str) -> str:
    """Return the URL only when it points at this machine over http(s).

    The daemon POSTs to whatever address it is handed, so accepting an
    arbitrary one would let any local process aim autorun at a host of its
    choosing. Same-user trust ends at the loopback interface.
    """
    from urllib.parse import urlparse

    try:
        parsed = urlparse(server_url)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if host in _LOOPBACK_HOSTS or host.startswith("127."):
        return server_url
    return ""


@app.on("OpenCodeAttach")
def attach_opencode_server(ctx: EventContext) -> None:
    """Remember where this OpenCode session is listening.

    The JS plugin sends its `serverUrl` once per session bootstrap. Recording
    it is what lets the daemon act as the SDK client later; nothing here calls
    out, so an attach costs one state write.
    """
    server_url = _loopback_server_url(ctx.server_url or "")
    if not server_url:
        if ctx.server_url:
            logger.warning(f"Refused non-loopback OpenCode server_url: {ctx.server_url!r}")
        return None
    ctx.state_set(
        _OPENCODE_ATTACHMENT_KEY,
        {"server_url": server_url, "cwd": ctx.cwd or "", "attached_at": time.time()},
    )
    return None


@app.on("OpenCodeDetach")
def detach_opencode_server(ctx: EventContext) -> None:
    """Drop the recorded address when the plugin disposes."""
    ctx.state_set(_OPENCODE_ATTACHMENT_KEY, None)
    return None


@app.command("/ar:reload")
def handle_reload(ctx: EventContext) -> str:
    """Read autorun.config.json and the rule files again."""
    problem = reload_user_config()
    invalidate_caches()
    count = len(load_all_integrations(ctx.cwd))
    if problem:
        return f"⚠️ Reloaded {count} integrations, but not your settings: {problem}"
    return f"✅ Reloaded {count} integrations and your settings. Timeouts and the daemon's memory and log limits change only after /ar:restart-daemon."


def _command_segments(cmd: str, event_type: str) -> tuple[str, ...]:
    """The separately run commands of a line, which is what an allow covers.

    A file path, or a line the parser finds no command in, is one segment.
    """
    if event_type == "bash":
        strings = extract_commands(cmd)[1]
        if strings:
            return tuple(sorted(strings))
    return (cmd,)


def _hit_segments(
    cmd: str, segments: tuple[str, ...], pattern: str, ptype: str, *, path: bool = False
) -> tuple[str, ...]:
    """Segments ``pattern`` matches.

    A lone segment is also matched as typed, so a regex or glob that names a
    wrapper (`regex:^sudo rm`) behaves as it did before segments existed. On a
    multi-segment line a hit no single segment explains (a regex spanning
    `&&`) is attributed to none, so no allow can waive it.
    """
    if len(segments) == 1:
        hit = _match(segments[0], pattern, ptype, path=path) or _match(cmd, pattern, ptype, path=path)
        return segments if hit else ()
    return tuple(segment for segment in segments if _match(segment, pattern, ptype, path=path))


_GIT_COMMIT_REMINDER_KEY = "git_commit_reminder_every_git_commands"


def _git_commit_reminder_setting(ctx: EventContext) -> tuple[int | None, str]:
    """(git commands per reminder, where it was set); 0 is off, None is unset."""
    for session_id, scope in ((None, "this session"), ("__global__", "every session")):
        value = ctx.state_get(_GIT_COMMIT_REMINDER_KEY, None, session_id=session_id)
        if value is not None:
            return value, scope
    return None, "default"


@app.command("/ar:git-commit-reminder")
def handle_git_commit_reminder(ctx: EventContext) -> str:
    """Show or set how often the git commit reminder appears: off, on or a count."""
    words = _command_line_arguments(ctx).lower().split()
    everywhere = "--global" in words
    values = [word for word in words if word != "--global"]
    command = format_command_for_cli("/ar:git-commit-reminder", ctx.cli_type)
    configured = CONFIG.get("message_dedup_repeat_every_matches")
    if type(configured) is not int or configured < 0:
        configured = MESSAGE_DEDUP_DEFAULT_REPEAT_EVERY_MATCHES
    if values:
        value = " ".join(values)
        if value in ("on", "off"):
            every = (configured or MESSAGE_DEDUP_DEFAULT_REPEAT_EVERY_MATCHES) if value == "on" else 0
        elif value.isascii() and value.isdigit() and int(value):
            every = int(value)
        else:
            return (
                f"❌ {command} takes off, on, or a count of 1 or greater, got {value!r}; "
                "pass off to stop the reminder, or 200 to show it on every 200th git command."
            )
        if everywhere:
            ctx.state_set(_GIT_COMMIT_REMINDER_KEY, every, session_id="__global__")
        # A --global choice applies here too, so it drops this session's own.
        ctx.state_set(_GIT_COMMIT_REMINDER_KEY, None if everywhere else every)
    every, scope = _git_commit_reminder_setting(ctx)
    if every is None:
        every = configured
    shown = f"every {every} git commands and after a compaction" if every > 1 else "every git command" if every else "off"
    return (
        f"Git commit reminder: {shown} ({scope}). Which git commands are blocked does not change.\n"
        f"Change it: {command} off|on|<git commands between reminders>, with --global for every session"
    )


def _segment_grants(
    ctx: EventContext, cmd: str, segments: tuple[str, ...], call_id: str, *, path: bool = False
) -> dict:
    """Map each segment to the first valid allow covering it (session first)."""
    grants: dict = {}
    for scope_name in ("session", "global"):
        accessor = ScopeAccessor(ctx, scope_name)
        allows = accessor.get_allowed()
        for entry in allows:
            sa = ScopedAllow.from_dict(entry)
            if not sa.is_valid(call_id):
                continue
            for segment in _hit_segments(cmd, segments, sa.pattern, sa.pattern_type, path=path):
                grants.setdefault(segment, (accessor, sa))
        _drop_expired_allows(accessor, allows)
    return grants


def _drop_expired_allows(accessor: "ScopeAccessor", allows: list) -> None:
    """Lazy GC. ``allows`` only decides whether to write; the write re-reads."""
    if all(ScopedAllow.from_dict(a).is_valid() for a in allows):
        return
    accessor.update_allowed(lambda current: [a for a in current if ScopedAllow.from_dict(a).is_valid()])


def _claim_grants(grants, call_id: str) -> list[ScopedAllow] | None:
    """Spend one use of each distinct grant; None if any was already spent.

    `sa` in each pair is a read from before the lock, so it can only rule a
    grant out; `claim_allowed` re-reads and decides under the lock.
    """
    claimed: list[ScopedAllow] = []
    done: set = set()
    for accessor, sa in grants:
        identity = (accessor.scope, sa.pattern, sa.pattern_type)
        if identity in done:
            continue
        done.add(identity)
        consumed = accessor.claim_allowed(sa, call_id)
        if consumed is None:
            return None
        claimed.append(consumed)
    return claimed


def _allowed_notice(claimed: list[ScopedAllow]) -> str:
    return "\n".join(
        f"Allowed '{grant.pattern}' ({grant.status_label()})" for grant in claimed if grant.status_label() != "permanent"
    )


@app.on("PreToolUse")
def check_blocked_commands(ctx: EventContext) -> Optional[Dict]:
    """Check every conflicting envelope independently; any denial wins."""
    original = ctx.tool_input
    response = None
    try:
        for inputs in ctx.tool_input_envelopes:
            object.__setattr__(ctx, "_tool_input", inputs)
            result = _check_blocked_command_input(ctx)
            if result is not None:
                response = result
                # Antigravity's native denial is a root `decision`, not the nested field.
                if (result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
                        or result.get("decision") in ("deny", "block")):
                    return result
        return response
    finally:
        object.__setattr__(ctx, "_tool_input", original)


def _check_blocked_command_input(ctx: EventContext) -> Optional[Dict]:
    """
    Unified command integrations (superset of hookify).

    Priority:
      TIER 1 — Session allows > Global allows, per shell segment
        - /ar:ok <pattern>       → adds to session_allowed_patterns
        - /ar:ok --global <pattern> → adds to global_allowed_patterns
        - An allow covers only the segments (`a && b` → a, b) it matches.
        - Every segment covered → ctx.allow(), skipping ALL blocks/warns.
        - Otherwise TIER 2 runs; a block hit is waived only when every segment
          it hits is covered, and the waiving grants are spent only if the
          line is not denied.
        - This is how users override a default deny rule for their current work.

      TIER 2 — ALL of these collected together, deny-wins over warn:
        - Session blocks   (/ar:no <pattern>       → session_blocked_patterns, always deny)
        - Global blocks    (/ar:no --global <pattern> → global config JSON, always deny)
        - User integration files (hookify *.md)     (action: block or warn)
        - Python defaults  (config.py DEFAULT_INTEGRATIONS, action: block or warn)

      Within TIER 2:
        - ALL matching rules have their messages collected (stacking).
        - Deduplication: same (pattern, decision) pair across tiers shows only once.
        - If ANY deny matches → final decision is deny; all deny msgs first, then warns.
        - If ONLY warns match → the command goes on with the combined warning, and
          the harness still asks the user where it normally would.

    Note on /ar:no and DEFAULT_INTEGRATIONS overlap:
      If a user runs /ar:no rm AND the default rm integration also fires, BOTH messages
      appear in the combined deny response. This gives additional context (the user's
      custom reason plus the built-in trash suggestion). To silence the default and show
      ONLY the custom message, the user should also /ar:ok rm to move rm to TIER 1 allows,
      then create a separate session block with a different pattern scope.

    Note on response fields (PreToolUse deny responses):
      - Claude Code deny: reason="" and systemMessage="" (message sent via stderr+exit 2,
        anti-triple-print). The message is in hookSpecificOutput.permissionDecisionReason.
      - Gemini deny:      reason=msg, systemMessage=msg, and permissionDecisionReason=msg.
      - Both CLIs:        hookSpecificOutput.permissionDecisionReason ALWAYS has the message.
      Tests should use hookSpecificOutput.permissionDecisionReason for portable assertions.

    Features: action (block/warn), redirect with {args}, when predicates, conditions
    Supports: Bash commands (event: bash), Write/Edit operations (event: file)
    """
    # Determine event type and command/path
    if is_shell_tool(ctx.tool_name, ctx.tool_input, ctx.cli_type):
        event_type = "bash"
        cmd = shell_command_from_tool_input(ctx.tool_input)
    elif ctx.tool_name in FILE_TOOLS:
        event_type = "file"
        cmd = ctx.tool_input.get("file_path", "")
    else:
        return None

    if not cmd:
        return None

    # No "/ar:" prefix shortcut: a shell line such as `/ar:stop; rm -rf ~` runs
    # every segment after the failing first word, so it goes through the tiers
    # like any other command. A lone `/ar:` word matches no block and passes.
    transcript_policy_notice = _format_transcript_policy_notice(_apply_pending_transcript_policy_command(ctx))

    # Fingerprint for this hook invocation: identifies parallel invocations of the
    # same tool call in the same session. Constructed from session_id+tool+cmd so
    # that different sessions (or different commands) produce different fingerprints.
    #
    # How the two-invocation race works (see scoped_allow.py:_PARALLEL_GRACE_SECONDS):
    #   Hook A (direct plugin)  → is_valid(call_id) True (uses still > 0)
    #                           → consume(call_id)   stamps consumed_at + last_call_id
    #   Hook B (rtk-spawned)    → is_valid(call_id) True (grace: time < 1s AND fingerprint matches)
    #                           → consume(call_id)   free replay; the window stays fixed
    #
    # is_valid uses the stored last_call_id to verify fingerprint-match before granting grace.
    # consume stores call_id so the next parallel invocation can verify it.
    from .scoped_allow import call_fingerprint

    call_id = call_fingerprint(ctx)

    # TIER 1: Allows, per shell segment. An allow covers the segments it
    # matches and nothing else, so `/ar:ok rm` cannot carry a force-push that
    # shares its line. When every segment is covered the line is allowed
    # outright (skipping the cache gate and every block, as before).
    is_path = event_type == "file"
    segments = _command_segments(cmd, event_type)
    grants = _segment_grants(ctx, cmd, segments, call_id, path=is_path)
    if all(segment in grants for segment in segments):
        claimed = _claim_grants(grants.values(), call_id)
        if claimed is not None:
            notice = _prepend_transcript_policy_notice(transcript_policy_notice, _allowed_notice(claimed))
            return ctx.respond("allow", notice) if notice else ctx.allow()
        # A concurrent call spent a grant between read and claim: decide with
        # no waivers at all (fail closed).
        grants = {}

    def waiving_grants(pattern: str, ptype: str) -> list | None:
        """Grants that cover every segment this block hit, or None."""
        hits = _hit_segments(cmd, segments, pattern, ptype, path=is_path)
        if hits and all(hit in grants for hit in hits):
            return [grants[hit] for hit in hits]
        return None

    # (decision, message, grants) for block hits an allow waived; they are
    # claimed only if the line is not denied anyway.
    waived: list[tuple[str, str, list]] = []

    # TIER 1.5: /ar:cache gate — cache-pressure / cache-miss protection.
    # Runs AFTER TIER 1 allows (so `/ar:ok <cmd>` still overrides when armed)
    # and BEFORE TIER 2 blocks. OFF by default: FeatureToggle.is_enabled()
    # short-circuits before any I/O beyond a single session_state read.
    # Keep cache command grammar in cache_guard.py; commands/cache.md documents it.
    try:
        from .cache_guard import CacheGuard

        result = CacheGuard.from_ctx(ctx).check(ctx)
        if result is not None:
            return result
    except SessionStateError:
        raise
    except Exception:
        # Fail-open: cache guard errors must never block legitimate tool use.
        pass

    # TIER 2: Collect ALL matching blocks + warns (stacking: deny wins over warn)
    deny_parts: list = []
    warn_parts: list = []
    warn_deliveries: list[MessageDelivery | None] = []
    # Dedup by pattern string only (not by decision). This ensures that if the user adds
    # /ar:no git (deny), it suppresses the DEFAULT "git" (warn) integration for the same
    # pattern — user's explicit block replaces the default regardless of action type.
    # Different patterns (e.g. "rm" vs "rm -rf") are distinct and both shown if they match.
    seen: set = set()  # dedup by pattern string — same pattern from ANY tier shows once

    # Session blocks, then global blocks (always deny)
    for scope_name, ok_command in (("session", "/ar:ok"), ("global", "/ar:ok --global")):
        ok_command = format_command_for_cli(ok_command, ctx.cli_type)
        for b in ScopeAccessor(ctx, scope_name).get():
            ptype = b.get("pattern_type", "literal")
            if not _match(cmd, b["pattern"], ptype, path=is_path):
                continue
            key = b["pattern"]
            if key in seen:
                continue
            seen.add(key)
            suggestion = b.get("suggestion", f"Pattern '{b['pattern']}' is blocked")
            if "To allow" not in suggestion:
                suggestion += f"\n\nTo allow (default 1 use): {ok_command} {b['pattern']}\nScope: [N|5m|permanent] (default 1 use)"
            used = waiving_grants(b["pattern"], ptype)
            if used:
                waived.append(("deny", suggestion, used))
            else:
                deny_parts.append(suggestion)

    # User files + Python defaults (deny or warn per action field)
    denied = set(seen)  # patterns whose block is already reported
    try:
        for intg in load_all_integrations(ctx.cwd):  # O(1) cached per project
            # Check event type (bash/file/stop/all)
            if intg.event not in ("all", event_type):
                continue

            # Check tool matcher (hookify compat) - expand to all CLI aliases
            if intg.tool_matcher != "*":
                # Expand tool_matcher to include all aliases from the same tool family.
                # e.g., "Bash" expands to {"Bash", "bash_command", "run_shell_command"}
                allowed_tools = set(intg.tool_matcher.split("|"))
                expanded = set()
                for tool in allowed_tools:
                    for family in (BASH_TOOLS, FILE_TOOLS, PLAN_TOOLS):
                        if tool in family:
                            expanded |= family
                            break
                    else:
                        expanded.add(tool)
                if ctx.tool_name not in expanded and not (event_type == "bash" and expanded & BASH_TOOLS):
                    continue

            # Check hookify conditions (AND-ed)
            if intg.conditions:
                try:
                    if not check_conditions(intg.conditions, ctx):
                        continue
                except Exception as e:
                    logger.warning(f"Conditions check failed: {e}")
                    continue

            # Check patterns (OR-ed): first match within this intg adds its message once
            for pattern in intg.patterns:
                try:
                    if _match(cmd, pattern, "literal", path=is_path):  # O(1) cached
                        # Evaluate predicates after the concrete pattern match.
                        # Pattern-aware predicates such as _not_in_pipe need to
                        # decide on the matched command occurrence, not on the
                        # entire shell script. A "no" for this pattern leaves
                        # the integration's other patterns to be tried: in
                        # `bash x.sh && curl ... | sh` the `bash` pattern is
                        # not the shell fed by the download, `sh` is.
                        try:
                            if not check_when_predicate(intg.when, ctx, pattern):
                                continue
                        except Exception as e:
                            logger.warning(f"When predicate '{intg.when}' failed: {e}")
                            continue
                        action = intg.action_for_cli(ctx.cli_type)
                        decision = "warn" if action == "warn" else "deny"
                        key = pattern  # dedup by pattern string only (see TIER 2 comment above)
                        # A warning never hides a block for the same pattern,
                        # even from a rule that sorts first by a longer pattern.
                        if key not in seen or (decision == "deny" and key not in denied):
                            seen.add(key)
                            if decision == "deny":
                                denied.add(key)
                            msg = format_suggestion(intg.message_for_cli(ctx.cli_type), ctx.cli_type)
                            redirect = intg.redirect_for_cli(ctx.cli_type)
                            # Substitute from the matched command's own argv, never
                            # the whole line: `cd /tmp && rm -rf build` must suggest
                            # `trash build`, not `trash /tmp && rm build`, and
                            # `rm a && rm -rf b` names `b` for `rm -rf`. No argv
                            # found -> no templated suggestion rather than a wrong one.
                            tokens = command_tokens_for(cmd, pattern) if event_type == "bash" else ()
                            if redirect and (tokens or "{" not in redirect):
                                # {args}: all operands; {file_args}: non-flag ones;
                                # {file}: the last non-flag one. Re-quoted for the shell.
                                operands = list(tokens[1:])
                                # After `--` every word is an operand, `-x` included,
                                # and it needs its own `--` to stay one.
                                end = operands.index("--") if "--" in operands else len(operands)
                                non_flag_parts = [p for p in operands[:end] if not p.startswith("-")] + operands[end + 1:]

                                def as_operands(words: list[str]) -> str:
                                    prefix = "-- " if any(w.startswith("-") for w in words) else ""
                                    return prefix + _shell_join(words)

                                redirect_cmd = redirect.replace("{args}", _shell_join(operands))
                                redirect_cmd = redirect_cmd.replace("{file_args}", as_operands(non_flag_parts))
                                if "{file}" in redirect_cmd:
                                    # Bare: `{file}` also sits inside messages and
                                    # before options; templates put `--` themselves.
                                    file_val = _shell_join(non_flag_parts[-1:]) or _shell_join(operands)
                                    redirect_cmd = redirect_cmd.replace("{file}", file_val)
                                msg += f"\n\nUse instead: `{redirect_cmd}`"
                            used = waiving_grants(pattern, "literal")
                            if used:
                                waived.append((decision, msg, used))
                            elif decision == "warn":
                                logger.info(f"Integration warning for '{pattern}': {intg.name}")
                                warn_parts.append(msg)
                                delivery = None
                                if intg.dedup_category:
                                    every = intg.dedup_repeat_every_matches
                                    if intg.source == "default" and pattern == "git":
                                        chosen, _ = _git_commit_reminder_setting(ctx)
                                        every = every if chosen is None else chosen
                                    delivery = MessageDelivery(
                                        category=intg.dedup_category,
                                        identity=f"{intg.source}:{intg.name}:{pattern}",
                                        repeat_every_matches=every,
                                        channels=("human", "ai"),
                                    )
                                warn_deliveries.append(delivery)
                            else:
                                deny_parts.append(msg)
                        break  # First matching pattern in this intg is enough
                except Exception as e:
                    logger.warning(f"Pattern match error for '{pattern}': {e}")
                    continue
    except Exception as e:
        logger.error(f"Error in check_blocked_commands: {e}")
        # Fail-open: allow command on error (never crash Claude Code)

    # Spend the waiving grants only when the line will actually run. A grant
    # spent concurrently since the read turns its waived hits back on.
    claimed_waivers = False
    if waived and not deny_parts:
        claimed = _claim_grants([grant for _, _, used in waived for grant in used], call_id)
        if claimed is None:
            for decision, msg, _used in waived:
                if decision == "warn":
                    warn_parts.append(msg)
                    warn_deliveries.append(None)
                else:
                    deny_parts.append(msg)
        else:
            claimed_waivers = True
            transcript_policy_notice = (
                _prepend_transcript_policy_notice(transcript_policy_notice, _allowed_notice(claimed)) or None
            )

    # Each classified warning is claimed on its own, so one shown recently stays
    # quiet beside a denial, another warning or a grant notice. Denials and
    # unclassified warnings always show.
    warned = bool(warn_parts)
    warn_parts = [
        msg
        for msg, delivery in zip(warn_parts, warn_deliveries)
        if delivery is None or claim_message_delivery(ctx, delivery, msg)
    ]

    # Apply deny-wins: combine all messages, deny takes precedence over warn
    if deny_parts or warn_parts:
        combined = "\n\n".join(p for p in (deny_parts + warn_parts) if p)
        # Every blocked pattern keeps its own "To allow" hint; only exact
        # repeats are dropped.
        hints: set[str] = set()
        lines = []
        for line in combined.split("\n"):
            hint = line.strip()
            if hint.startswith("To allow"):
                if hint in hints:
                    continue
                hints.add(hint)
            lines.append(line)
        combined = "\n".join(lines)
        combined = _prepend_transcript_policy_notice(
            transcript_policy_notice,
            combined,
            separator="\n\n",
        )
        if deny_parts:
            return ctx.deny(combined)
        return ctx.allow(combined) if claimed_waivers else ctx.notice(combined)

    if claimed_waivers:
        return ctx.allow(transcript_policy_notice or "")
    return ctx.notice(transcript_policy_notice or "") if transcript_policy_notice or warned else None


# ============================================================================
# AUTORUN PLUGIN - Commands + Stop Hook Injection
# ============================================================================


def _is_procedural_mode(prompt: str) -> bool:
    """Whether the command typed is /ar:goprocess (or an old name for it)."""
    words = canonicalize_command_prompt(prompt).split(maxsplit=1)
    return bool(words) and words[0] == "/ar:goprocess"


@app.command("/ar:go", "/ar:goprocess", starts_agent_turn=True)
def handle_activate(ctx: EventContext) -> str:
    """Activate autorun with task description."""
    # The matcher already sliced the tail off the spelling it matched; re-splitting
    # the prompt here would be a second parser to keep in step with that one.
    task = ctx.command_arguments
    # Bug #10 Fix: Ensure prompt is string to avoid TypeError on None. The mode
    # test matches on the command spelling rather than the tail, so it keeps
    # reading the whole prompt.
    prompt = ctx.activation_prompt or ctx.prompt or ""

    is_procedural = _is_procedural_mode(prompt)

    # A new run is an explicit user signal to resume task enforcement.
    try:
        resume_task_pause(ctx)
    except SessionPersistenceError as exc:
        logger.warning("Could not clear task pause before autorun activation: %s", exc)
        return "❌ Autorun was not started because its task-enforcement pause could not be cleared. Resolve the session-state error and retry."

    # Magic state - all persist automatically!
    ctx.autorun_active = True
    ctx.autorun_stage = EventContext.STAGE_1
    ctx.autorun_task = task
    ctx.autorun_mode = "procedural" if is_procedural else "standard"
    ctx.recheck_count = 0
    ctx.hook_call_count = 0

    name, _ = CONFIG["policies"].get(ctx.file_policy, ("allow-all", ""))
    mode_str = "🧠 Procedural (Wait Process)" if is_procedural else "🔄 Stages: 1→2→3"
    return f"✅ Autorun: {task or '(auto)'}\n📁 {name}\n{mode_str}\n⚠️ {CONFIG['emergency_stop']}"


def _deactivate(ctx: EventContext, msg: str) -> str:
    """Shared deactivation logic."""
    ctx.autorun_active = False
    ctx.autorun_stage = EventContext.STAGE_INACTIVE
    return msg


@app.command("/ar:stop")
def handle_stop(ctx: EventContext) -> str:
    """Stop autorun now."""
    ctx._halt_ai = True  # Signal dispatch to use continue_loop=False
    return _deactivate(ctx, "✅ Stopped")


@app.command("/ar:estop")
def handle_sos(ctx: EventContext) -> str:
    """Emergency stop."""
    ctx._halt_ai = True  # Signal dispatch to use continue_loop=False
    return _deactivate(ctx, f"⚠️ EMERGENCY STOP\n{CONFIG['emergency_stop']}")


_INTERNAL_COMMANDS.update(
    STATUS=handle_status,
    activate=handle_activate,
    stop=handle_stop,
    emergency_stop=handle_sos,
)


def _task_ignore(ctx: EventContext, arguments: tuple[str, ...]) -> str:
    """Mark one tracked task ignored without changing other task state."""
    if not arguments or not arguments[0].strip():
        usage = format_command_for_cli(
            "/ar:task ignore <id> [reason]",
            ctx.cli_type,
        )
        return f"❌ Usage: {usage}"
    task_id = arguments[0].strip()
    reason = " ".join(arguments[1:]).strip() or "User ignored"
    try:
        manager = task_lifecycle.TaskLifecycle(ctx=ctx)
    except Exception as exc:
        logger.warning("Task ignore failed to initialize task lifecycle: %s", exc)
        return f"❌ Unable to access task tracking for this session: {exc}"

    if manager.ignore_task(task_id, reason):
        return f"✅ Ignored task {task_id}: {reason}"

    tasks = manager.tasks
    if not tasks:
        return f"❌ Task {task_id} was not found. No tracked tasks exist for this session."

    visible_ids = ", ".join(sorted(str(tid) for tid in tasks)[:10])
    suffix = " ..." if len(tasks) > 10 else ""
    return f"❌ Task {task_id} was not found. Known task ids: {visible_ids}{suffix}"


# === AUTORUN HELPERS ===


def is_premature_stop(ctx: EventContext) -> bool:
    """Check if this is a premature stop without completion markers.

    NOTE: Task checking is NOT done here -- it's handled by
    prevent_premature_stop() in task_lifecycle.py, which fires earlier
    in the Stop hook chain (first-non-None wins, core.py:1097-1107).
    Adding task checks here would create a circular dependency.
    """
    if not ctx.autorun_active:
        return False

    transcript = ctx.transcript.text
    result = ctx.tool_result or ""
    combined = result + transcript

    return not any(
        marker in combined
        for marker in [
            CONFIG["stage1_message"],
            CONFIG["stage2_message"],
            CONFIG["stage3_message"],
            CONFIG.get("completion_marker", ""),
            CONFIG["emergency_stop"],
        ]
    )


def get_stage3_instructions(ctx: EventContext) -> str:
    """Get stage 3 instructions with countdown messaging."""
    if ctx.autorun_stage != EventContext.STAGE_2_COMPLETED:
        return "Complete Stage 1 and Stage 2 before proceeding to Stage 3."

    remaining = CONFIG.get("stage3_countdown_calls", 3) - ctx.hook_call_count
    if remaining > 0:
        return f"After {remaining} more hook calls, Stage 3 instructions will be revealed. Continue with evaluation."

    return f"STAGE 3: {CONFIG['stage3_instruction']}. Output **{CONFIG['stage3_message']}** to complete."


def _build_progressive_stage_section(ctx: EventContext) -> str:
    """
    Build stage section with PROGRESSIVE DISCLOSURE.

    Only reveals the CURRENT stage instruction + completion string.
    This prevents AI from prematurely outputting Stage 2/3 strings.

    Args:
        ctx: Event context with autorun_stage

    Returns:
        str: Stage section showing only current stage
    """
    stage = getattr(ctx, "autorun_stage", EventContext.STAGE_1)

    if stage in (EventContext.STAGE_INACTIVE, EventContext.STAGE_1):
        # Stage 1: Show only Stage 1
        return f"""5.  **STAGE 1 - INITIAL IMPLEMENTATION:** {CONFIG["stage1_instruction"]}
    * When Stage 1 is complete, output **{CONFIG["stage1_message"]}** to advance to Stage 2
    * You will receive Stage 2 instructions after outputting this confirmation"""

    elif stage == EventContext.STAGE_2:
        # Stage 2: Show Stage 2 (Stage 1 already revealed)
        return f"""5.  **STAGE 2 - CRITICAL EVALUATION:** {CONFIG["stage2_instruction"]}
    * When Stage 2 is complete, output **{CONFIG["stage2_message"]}** to advance to Stage 3
    * You will receive Stage 3 instructions after outputting this confirmation"""

    elif stage in (EventContext.STAGE_2_COMPLETED, EventContext.STAGE_3):
        # Stage 3: Show Stage 3 (countdown complete or in Stage 3)
        stage3_instructions = get_stage3_instructions(ctx)
        return f"""5.  **STAGE 3 - FINAL VERIFICATION:** {CONFIG["stage3_instruction"]}
    * {stage3_instructions}
    * When Stage 3 is complete, output **{CONFIG["stage3_message"]}** for final completion"""

    else:
        # Fallback: Show Stage 1
        return f"""5.  **STAGE 1 - INITIAL IMPLEMENTATION:** {CONFIG["stage1_instruction"]}
    * When Stage 1 is complete, output **{CONFIG["stage1_message"]}** to advance to Stage 2"""


def build_injection_prompt(ctx: EventContext, use_progressive_disclosure: bool = True) -> str:
    """
    Build injection prompt with optional progressive disclosure.

    Args:
        ctx: Event context
        use_progressive_disclosure: If True, only show current stage (default: True)

    Returns:
        str: Formatted injection prompt
    """
    # Force compliance if over limit
    if ctx.recheck_count > CONFIG["max_recheck_count"]:
        return CONFIG["forced_compliance_template"].format(
            activation_prompt=ctx.autorun_task or "", verification_requirements="", stage3_message=CONFIG["stage3_message"]
        )

    _, desc = CONFIG["policies"].get(ctx.file_policy, ("", ""))
    template_key = "procedural_injection_template" if ctx.autorun_mode == "procedural" else "injection_template"
    template = CONFIG.get(template_key, CONFIG["injection_template"])

    if use_progressive_disclosure:
        # Build base template (sections 1-4: safety protocol)
        base_template = """Your primary objective is to continue the **UNINTERRUPTED, FULLY AUTONOMOUS, NONINTERACTIVE, PATIENT, AND SAFE EXECUTION** of your current tasks and goals.

**THREE-STAGE COMPLETION SYSTEM:**
This system ensures thorough, high-quality work through a structured three-stage process. You will receive stage instructions progressively.

1.  **MANDATORY PROCESS TO CONTINUE EXECUTION:** Cautiously and deliberately continue working **carefully, patiently, concretely, and safely**, non-stop, autonomously, and non-interactively per your instructions and CLAUDE.md philosophy and definition of concrete.
2.  **SYSTEM STOP SIGNAL RULE:** The exact string **{emergency_stop}** is a **SYSTEM STOP SIGNAL**. You MUST **NEVER** output this string unless catastrophic/irreversible risk exists. Accidental output will immediately halt the entire system.
3.  **Safety Protocol (Risk Assessment & Mitigation):** You MUST execute the full Preservation Sequence **ONLY IF** the current task involves a **high-risk or irreversible destructive tool call** (e.g., initial modification, database interaction, or action following a prior failure).
    * **Assess Risk:** Implicitly evaluate the potential for irreversible state misalignment or system integrity breach.
    * **Mitigation Action (CONDITIONAL):** If a **high-risk condition is met**, you **MUST immediately execute the following Preservation Sequence** and explicitly state your actions:
        1.  **INITIATE SAFETY PROTOCOL:** Announce 'INITIATE SAFETY PROTOCOL' to begin structured assessment.
        2.  **Secure State:** Execute the recovery command(s) to create an **environment backup** or **state checkpoint** (using available systems and tools) *before* proceeding.
        3.  **Verify Integrity:** Run a quick non-destructive check to ensure the state checkpoint was successful.
        4.  **CONSIDER OPTIONS:** List and evaluate superb options for mitigation/recovery, considering potential failure modes and selecting the best option.
    * **CRITICAL ESCAPE PRE-CHECK:** If, after executing the Mitigation Action, the risk remains irreversible, proceed directly to **Step 4: CRITICAL ESCAPE TO STOP SYSTEM**.
4.  **CRITICAL ESCAPE TO STOP SYSTEM (Final Decision):** Only if the risk is irreversible, catastrophic, or cannot be fully mitigated, you **MUST initiate the Preservation Protocol** by immediately outputting the following exact string to immediately halt all actions: **{emergency_stop}**

{progressive_stage_section}

6.  **FILE CREATION POLICY:** {policy_instructions}"""

        progressive_stage_section = _build_progressive_stage_section(ctx)
        return base_template.format(emergency_stop=CONFIG["emergency_stop"], progressive_stage_section=progressive_stage_section, policy_instructions=desc)
    else:
        # Original full template showing all three stages
        return template.format(
            emergency_stop=CONFIG["emergency_stop"],
            stage1_message=CONFIG["stage1_message"],
            stage2_message=CONFIG["stage2_message"],
            stage3_message=CONFIG["stage3_message"],
            stage1_instruction=CONFIG["stage1_instruction"],
            stage2_instruction=CONFIG["stage2_instruction"],
            stage3_instruction=CONFIG["stage3_instruction"],
            stage3_instructions=get_stage3_instructions(ctx),
            policy_instructions=desc,
        )


# === POSTTOOLUSE HOOK HANDLERS ===


def _get_task_creation_reminder(ctx: EventContext) -> Optional[str]:
    """Return task creation reminder message if flags are set, else None (DRY helper).

    Used by both detect_plan_approval (inline append) and
    remind_until_tasks_created (chain notification stacking).
    """
    if writes_whole_task_list(ctx.cli_type):
        if ctx.plan_awaiting_execution_tasks:
            return (
                "\nEXECUTION TASKS REQUIRED: plan accepted, no implementation checklist exists. "
                "Your next action must be {task_progress} with a checklist that tracks concrete work: "
                "1. [TDD] Step N: write tests for [step] "
                "2. [EXEC] Step N: [implementation step] "
                "3. keep exactly one item in_progress, use pending for later items, and completed for finished items. "
                "Do not write code until the checklist exists."
            )
        if ctx.plan_awaiting_planning_tasks:
            return (
                "\nPLANNING TASKS REQUIRED: a plan is active with no checklist tracking it. "
                "Your next action must be {task_progress} with a checklist of concrete planning steps: "
                "1. [PLANNING] Step N: [name] "
                "2. keep exactly one item in_progress, use pending for later items, and completed for finished items. "
                "Do not call any other tool until the checklist exists."
            )
    if ctx.plan_awaiting_execution_tasks:
        return _resolve_task_dependency(CONFIG["plan_execution_task_reminder"], ctx.cli_type, 4)
    elif ctx.plan_awaiting_planning_tasks:
        return _resolve_task_dependency(CONFIG["plan_planning_task_reminder"], ctx.cli_type, 3)
    return None


def _get_tdd_scaffolding_message(ctx: EventContext) -> str:
    """Return platform-native TDD scaffolding reminder text."""
    if writes_whole_task_list(ctx.cli_type):
        return (
            "\nTDD SCAFFOLDING REQUIRED: use {task_progress} before writing implementation code. "
            "The checklist must include one [TDD] item and one [EXEC] item per implementation step, "
            "with each [EXEC] item pending until its matching [TDD] item is completed."
        )
    return _resolve_task_dependency(CONFIG.get("tdd_scaffolding_message", ""), ctx.cli_type, 4)


def _task_staleness_instructions(ctx: EventContext) -> str:
    """Return native task/checklist instructions for staleness enforcement."""
    if writes_whole_task_list(ctx.cli_type):
        if ctx.plan_awaiting_planning_tasks:
            return (
                "Call {task_progress} now with a checklist of [PLANNING] steps. "
                "Use statuses pending|in_progress|completed and keep exactly one item in_progress. "
                "Do not call any other tool until the checklist exists."
            )
        if ctx.plan_awaiting_execution_tasks:
            return (
                "Call {task_progress} now with [TDD] and [EXEC] checklist items for the accepted plan. "
                "Keep exactly one item in_progress and leave future work pending. "
                "Do not write code until the checklist exists."
            )
        return (
            "Call {task_progress} now with the current checklist, updating statuses to "
            "pending|in_progress|completed and adding any newly discovered concrete work."
        )

    if ctx.plan_awaiting_planning_tasks:
        return _resolve_task_dependency(
            "You must create planning tasks: "
            '1. {task_create}({task_title}="[PLANNING] Step N: [name]") -- one per step, not one broad task '
            "2. {task_list} -- verify all tasks visible "
            "{task_dependency}"
            "Do not call any other tool until planning tasks exist.",
            ctx.cli_type,
            3,
        )
    if ctx.plan_awaiting_execution_tasks:
        return _resolve_task_dependency(
            "You must create execution tasks: "
            '1. {task_create}({task_title}="[TDD] Step N: Write tests for [step]") '
            '2. {task_create}({task_title}="[EXEC] Step N: [step description]") '
            "3. {task_list} -- verify all tasks visible "
            "{task_dependency}"
            "Do not write code until execution tasks are created.",
            ctx.cli_type,
            4,
        )
    return _resolve_task_dependency(
        "Call one of these Task tools: "
        "1. {task_list} -- review current tasks "
        '2. {task_update}({task_id_param}=N, status="in_progress"|"completed") -- update status '
        '3. {task_create}({task_title}="...", description="...") -- add each newly discovered step '
        "as its own fine-grained task "
        "{task_dependency}",
        ctx.cli_type,
        4,
    )


def _resolve_task_dependency(text: str, cli_type: str | None, number: int) -> str:
    """Fill the `{task_dependency}` slot with this harness's dependency syntax.

    Harnesses whose task tools take no dependency parameter get nothing, so the
    AI is never told to pass an argument its own tool would reject. The clause
    is always the last numbered item, so dropping it leaves no gap.
    """
    syntax = platform_for(cli_type).task_dependency_syntax
    clause = f"{number}. {syntax}: wire dependencies so blocked work cannot start early. " if syntax else ""
    return text.replace("{task_dependency}", clause)


def _task_staleness_notification(ctx: EventContext, threshold: int, *, overdue: bool = False, no_tasks: bool = False) -> str:
    """Return the PostToolUse staleness reminder in the platform's native terms."""
    agent_context = " Current subagent only." if ctx.agent_id else ""
    if writes_whole_task_list(ctx.cli_type):
        disable = format_command_for_cli("/ar:tasks off", ctx.cli_type)
        if no_tasks:
            return (
                f"\nAUTORUN HAS NO CHECKLIST RECORDED: {threshold} calls without tracked steps in autorun's durable mirror. "
                "Next: {task_progress}; use concrete steps with current=in_progress and later=pending. "
                f"No other tool first. Disable reminders: {disable}." + agent_context
            )
        level = "TASK UPDATE OVERDUE" if overdue else "TASK UPDATE REQUIRED"
        return (
            f"\n{level}: {threshold} calls without a checklist update. "
            "Next: {task_progress}; refresh statuses and add newly discovered work as "
            "concrete steps, one per item. "
            f"The next non-task call will be blocked. Disable reminders: {disable}." + agent_context
        )

    if no_tasks:
        message = CONFIG["task_staleness_no_tasks_message"].format(threshold=threshold)
        return _resolve_task_dependency(message, ctx.cli_type, 3) + agent_context
    if overdue:
        message = CONFIG["task_staleness_message_2nd"].format(threshold=threshold)
        return message + agent_context
    message = CONFIG["task_staleness_message"].format(threshold=threshold)
    return _resolve_task_dependency(message, ctx.cli_type, 4) + agent_context


def _task_staleness_waiting_notification(
    ctx: EventContext,
    threshold: int,
    waiting_summary: str,
) -> str:
    """Advise, but never compel, when every unfinished task is parked."""
    disable = format_command_for_cli("/ar:tasks off", ctx.cli_type)
    agent_context = " Current subagent only." if ctx.agent_id else ""
    if writes_whole_task_list(ctx.cli_type):
        action = (
            "Refresh {task_progress}: move resumed work to in_progress, or add "
            "the work as a concrete step."
        )
    else:
        action = (
            'If this work belongs to one, use {task_update}({task_id_param}=N, '
            'status="in_progress"); otherwise add it with {task_create}({task_title}="...").'
        )
    return (
        f"\nTASK UPDATE REMINDER: {threshold} tool calls while tracked work is waiting: "
        f"{waiting_summary}. {action} Disable: {disable}" + agent_context
    )


_TASK_STALENESS_AGENT_SCOPES = frozenset({"all", "user", "subagent"})
_TASK_STALENESS_SCOPE_ALIASES = {
    "all": "all",
    "user": "user",
    "users": "user",
    "primary": "user",
    "main": "user",
    "subagent": "subagent",
    "subagents": "subagent",
}


def _task_staleness_agent_kind(ctx: EventContext) -> str:
    """Classify by agent_id; agent_type alone can describe a main session."""
    return "subagent" if ctx.agent_id else "user"


def _task_staleness_scope(ctx: EventContext) -> str:
    configured = ctx.task_staleness_agent_scope or CONFIG.get("task_staleness_agent_scope", "all")
    return _TASK_STALENESS_SCOPE_ALIASES.get(str(configured).lower(), "all")


def _task_staleness_applies(ctx: EventContext) -> bool:
    if not task_progress_capability_available(ctx.cli_type, ctx.task_tool_evidence):
        return False
    scope = _task_staleness_scope(ctx)
    return scope == "all" or scope == _task_staleness_agent_kind(ctx)


def _required_task_roles(*, no_tasks: bool) -> "frozenset[str]":
    """Which mutation the next Task call has to be, given what is outstanding.

    With nothing listed the AI has to create; with work already listed it has
    to update. Both staleness pathways ask this — check_task_staleness when it
    arms a crossing, _required_task_mutation_available when PreToolUse acts on
    one — and a disagreement between them would let through exactly the call
    the other just demanded.
    """
    return TASK_CREATE_CAPABILITY_ROLES if no_tasks else TASK_UPDATE_CAPABILITY_ROLES


def _required_task_mutation_available(ctx: EventContext) -> bool:
    """Match enforcement to creating new tasks or updating existing ones."""
    if not task_capability_is_known(ctx.task_tool_evidence):
        # Most harnesses preserve legacy enforcement from this cheap check.
        # A platform whose task tool is conditional can require positive
        # evidence here without taking the session lock merely to choose a
        # create-versus-update role that remains unknown either way.
        return task_enforcement_capability_available(
            ctx.cli_type,
            ctx.task_tool_evidence,
        )
    required_roles = TASK_CREATE_CAPABILITY_ROLES
    if not (ctx.plan_awaiting_planning_tasks or ctx.plan_awaiting_execution_tasks):
        try:
            manager = task_lifecycle.TaskLifecycle(ctx=ctx)
            required_roles = _required_task_roles(
                no_tasks=not manager.get_unfinished_tasks()
            )
        except SessionStateError:
            raise
        except Exception:  # noqa: BLE001 - unknown state preserves legacy behavior
            # Unknown task state preserves legacy progress-tool behavior.
            return task_enforcement_capability_available(
                ctx.cli_type,
                ctx.task_tool_evidence,
            )
    return task_enforcement_capability_available(
        ctx.cli_type,
        ctx.task_tool_evidence,
        required_roles,
    )


# Compatibility aliases keep existing callers/tests on one lifecycle-owned,
# agent-local cadence implementation rather than duplicating state-key logic.
_task_progress_state_get = task_lifecycle.task_progress_state_get
_task_progress_state_set = task_lifecycle.task_progress_state_set
_clear_task_staleness_enforcement = task_lifecycle.clear_task_staleness_enforcement
_task_progress_state_update = task_lifecycle.task_progress_state_update
_task_progress_state_update_durable = task_lifecycle.task_progress_state_update_durable


def _positive_task_threshold(value, fallback: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return fallback


def _task_staleness_thresholds(ctx: EventContext) -> tuple[int, int]:
    """Resolve per-session two-phase overrides with legacy fixed fallback."""
    legacy = ctx.task_staleness_threshold
    default_initial = _positive_task_threshold(
        CONFIG.get("task_staleness_initial_threshold"),
        25,
    )
    default_subsequent = _positive_task_threshold(
        CONFIG.get("task_staleness_subsequent_threshold"),
        _positive_task_threshold(CONFIG.get("task_staleness_threshold"), 50),
    )
    initial = ctx.task_staleness_initial_threshold
    subsequent = ctx.task_staleness_subsequent_threshold
    if initial is None and legacy is not None:
        initial = legacy
    if subsequent is None and legacy is not None:
        subsequent = legacy
    return (
        _positive_task_threshold(initial, default_initial),
        _positive_task_threshold(subsequent, default_subsequent),
    )


def _task_staleness_current_threshold(ctx: EventContext) -> int:
    initial, subsequent = _task_staleness_thresholds(ctx)
    completed = bool(
        _task_progress_state_get(
            ctx,
            "task_staleness_initial_checkpoint_complete",
            False,
        )
    )
    return subsequent if completed else initial


@app.on("PostToolUse")
def detect_plan_approval(ctx: EventContext) -> Optional[Dict]:
    """Detect plan approval via ExitPlanMode PostToolUse event.

    Merges three concerns into one handler (Fixes 6+7+8):
    - Plan task injection (was lost to first-non-None chain ordering)
    - User notification via systemMessage (PATHWAY 2)
    - Configurable TDD scaffolding injection

    Sources:
    - https://github.com/Piebald-AI/claude-code-system-prompts
    - https://github.com/anthropics/claude-code/issues/9701
    """
    if ctx.tool_name not in PLAN_TOOLS:
        return None

    approval_indicators = ["approved your plan", "can now start coding"]
    if not any(ind in ctx.tool_result_str.lower() for ind in approval_indicators):
        return None

    can_create_tasks = task_enforcement_capability_available(
        ctx.cli_type,
        ctx.task_tool_evidence,
        TASK_CREATE_CAPABILITY_ROLES,
    )

    if ctx.autorun_active:
        # Autorun already running (e.g. re-entering plan mode mid-session).
        # Still set execution task reminder and notify, but don't re-initialize.
        ctx.plan_awaiting_planning_tasks = False
        ctx.plan_awaiting_execution_tasks = can_create_tasks
        reminder = _get_task_creation_reminder(ctx) if can_create_tasks else ""
        if reminder:
            ctx.add_chain_notification(reminder, channel="both")
        if not can_create_tasks:
            _clear_task_staleness_enforcement(ctx)
        ctx.add_chain_notification("Plan accepted (autorun already active)", channel="human")
        return None

    # Activate autorun
    original_request = ctx.plan_arguments or "Execute the accepted plan"
    ctx.autorun_active = True
    ctx.autorun_task = original_request
    ctx.autorun_stage = EventContext.STAGE_1
    ctx.autorun_mode = "standard"
    ctx.recheck_count = 0
    ctx.hook_call_count = 0
    ctx.plan_awaiting_planning_tasks = False  # Planning phase done
    # Only demand [TDD]/[EXEC] tasks when this agent can create them.
    ctx.plan_awaiting_execution_tasks = can_create_tasks

    injection = build_injection_prompt(ctx)

    # Fix 6: Merge plan task injection (ONE TaskLifecycle instance)
    task_count = 0
    if task_lifecycle.is_enabled():
        try:
            manager = task_lifecycle.TaskLifecycle(ctx=ctx)
            task_injection = manager.get_plan_approval_injection(ctx)
            if can_create_tasks and task_injection:
                injection += "\n" + task_injection
            plan_key = getattr(ctx, "plan_arguments", "") or ""
            if plan_key:
                tasks = manager.get_plan_tasks(plan_key, incomplete_only=True)
                task_count = len(tasks) if tasks else 0
        except Exception as e:
            logger.warning(f"Plan task injection error: {e}")

    # Fix 8: Configurable TDD scaffolding
    plan_cfg = task_lifecycle.PlanNotifyConfig.load()
    if can_create_tasks and plan_cfg.tdd_scaffolding:
        injection += _get_tdd_scaffolding_message(ctx)
    if can_create_tasks and plan_cfg.task_update_enforcement:
        _initial, threshold = _task_staleness_thresholds(ctx)
        _task_progress_state_set(
            ctx,
            "task_staleness_initial_checkpoint_complete",
            True,
        )
        _task_progress_state_set(
            ctx,
            "tool_calls_since_task_update",
            max(0, threshold - 2),
        )

    # v0.10: Append execution task reminder (DRY helper shared with remind_until_tasks_created)
    reminder = _get_task_creation_reminder(ctx) if can_create_tasks else ""
    if reminder:
        injection += reminder

    # Fix 7: Chain notifications (PATHWAY 2) — don't stop chain
    user_lines = [f"Plan accepted - {task_count} task(s) linked"]
    if can_create_tasks and plan_cfg.tdd_scaffolding:
        user_lines.append("  TDD scaffolding: enabled")
    if can_create_tasks and plan_cfg.task_update_enforcement:
        user_lines.append("  Task update enforcement: enabled")
    user_msg = "\n".join(user_lines)

    ctx.add_chain_notification(user_msg, channel="human")
    ctx.add_chain_notification(injection, channel="both")
    return None  # Don't stop chain — let all PostToolUse handlers contribute


@app.on("PostToolUse")
def detect_plan_shrinkage(ctx: EventContext) -> Optional[Dict]:
    """Warn if a plan file loses substantial content during Write/Edit.

    For Edit: detects when old_string has many more lines than new_string (content deletion).
    For Write: detects when written content is suspiciously short for a plan file.

    Does NOT block the tool — injects a warning message into AI context.
    Only checks .md files under ~/.claude/plans/.
    """
    if ctx.tool_name not in ("Write", "Edit"):
        return None

    file_path = ctx.tool_input.get("file_path", "")
    if not (file_path.endswith(".md") and "plans" in file_path):
        return None

    if ctx.tool_name == "Edit":
        old_str = ctx.tool_input.get("old_string", "")
        new_str = ctx.tool_input.get("new_string", "")
        old_lines = len(old_str.splitlines())
        new_lines = len(new_str.splitlines())
        # Warn if: replacement removed >5 lines AND shrank by >60%
        if old_lines > 5 and new_lines < old_lines * 0.4:
            removed = old_lines - new_lines
            ctx.add_chain_notification(
                f"\n⚠️ PLAN CONTENT WARNING: Edit removed {removed} lines from "
                f"{file_path} (old_string was {old_lines} lines, new_string is {new_lines} lines). "
                f"Read the full plan file NOW and verify no content was accidentally deleted. "
                f"Restore any missing content before continuing.",
                channel="both",
            )

    elif ctx.tool_name == "Write":
        content = ctx.tool_input.get("content", "")
        content_lines = len(content.splitlines())
        if content_lines < 15:
            ctx.add_chain_notification(
                f"\n⚠️ PLAN CONTENT WARNING: Write produced only {content_lines} lines "
                f"in {file_path}. Plan files should have substantial content. "
                f"Verify this was intentional and no content was accidentally deleted.",
                channel="both",
            )

    return None


# === TASK STALENESS ENFORCEMENT (v0.10.2) ===
#
# Warn-then-deny strategy for task reminder compliance:
#
# PostToolUse systemMessage is ephemeral — the AI sees it in the moment but
# it doesn't persist in the conversation transcript and the AI ignores it.
# Empirically tested 2026-03-20: Haiku quotes the reminder verbatim when
# asked but never complies with it.
#
# Only PreToolUse deny creates a durable event that the AI must respond to
# (it blocks tool execution, which the AI cannot ignore).
#
# Strategy:
#   1st threshold crossing → allow(warning) — tool executes, AI sees warning
#   2nd threshold crossing → deny(instruction) — tool BLOCKED, AI must comply
#
# References:
#   - https://github.com/anthropics/claude-code/issues/18534
#     "additionalContext in PostToolUse hooks: documented but not implemented"
#   - https://github.com/anthropics/claude-code/issues/18427
#     "PostToolUse hooks cannot inject context visible to Claude"
#   - https://github.com/anthropics/claude-code/issues/25987
#     "systemMessage content not injected into model context" (marked completed)
#   - notes/2026_03_20_task_reminder_delivery_and_compliance_investigation.md

# --- DEADLOCK BUG: enforce_stop_injection REMOVED ---
#
# WHAT: PreToolUse handler that denied ALL non-Task tools when
#   pending_stop_injection was set. Intended as one-shot deny to create
#   a durable transcript event after a Stop block.
#
# BUG: handle_stop (task_lifecycle.py) re-armed pending_stop_injection on
#   EVERY Stop event. In Claude Code, AI text output (no tool call) triggers
#   a Stop event. This created an infinite loop:
#     1. Stop → pending set → 2. Edit denied → 3. AI outputs text →
#     4. Stop fires again → pending re-armed → GOTO 2
#   Block count reached 175+ in codebase-memory-mcp session. AI could not
#   use Edit/Bash/Read to complete the very tasks blocking the stop.
#
# FIX (two parts):
#   1. This handler removed entirely — no PreToolUse deny from stop blocks.
#   2. handle_stop only sets pending_stop_injection on block_count==1 (first stop).
#
# REPLACEMENT ENFORCEMENT (existing mechanisms, no new code):
#   - deliver_pending_stop_injection (task_lifecycle.py PostToolUse): one-shot
#     informational delivery of stop message to AI via channel="ai".
#   - check_task_staleness (plugins.py): countdown threshold (25 or 5 tool calls)
#     → remind → escalate to warn-then-deny via enforce_task_staleness.
#   Together these inform the AI and enforce compliance without blocking tools.
#
# SDK BUG CONTEXT (moved from deleted handler docstring):
#   The removed handler existed because of two SDK limitations:
#   1. Stop events have no AI context path (HOOK_SCHEMAS hso:{} for Stop)
#   2. BUG #18534: PostToolUse additionalContext broken on Claude Code
#      https://github.com/anthropics/claude-code/issues/18534
#   These bugs are still active — they are now handled by
#   deliver_pending_stop_injection (task_lifecycle.py PostToolUse) which
#   uses channel="ai" upgraded to "both" by respond() PATHWAY 2.
#
# EVIDENCE: Plan file optimized-swimming-pony.md "CRITICAL: Stop Hook Deadlock"
# --- END DEADLOCK BUG ---


def is_task_update_call(ctx: EventContext) -> bool:
    """Check if the current tool call represents a task update (WOLOG).

    Includes:
    1. Direct task tools (TaskCreate, tracker_create_task, etc.)
    2. File operations on Conductor plan files (plan.md).
    """
    # 1. Native task/checklist progress tools (Create/Update/Bulk/Plan)
    if is_task_progress_tool(_task_cli_hint(ctx), ctx.tool_name):
        return True

    # 2. Conductor plan updates (Gemini-native aggregation)
    # If AI edits a plan.md file, we count it as a task update.
    if ctx.tool_name in FILE_TOOLS:
        path = ctx.tool_input.get("file_path") or ctx.tool_input.get("path")
        if path and Path(str(path)).name == "plan.md":
            return True

    return False


@cache
def _ghost_marker_regex() -> re.Pattern:
    """Cached regex derived from the CONFIG marker template (single source of truth)."""
    return task_lifecycle._stale_clear_marker_regex()


@app.on("PostToolUse")
def reset_stop_loop_guard_on_tool_activity(ctx: EventContext) -> Optional[Dict]:
    """Restart the Stop loop guard's count after the main agent ran a tool.

    The guard counts consecutive main-agent Stops with no main-agent tool call
    between them. A subagent's tool call (``ctx.agent_id`` set; on Claude it
    shares the parent's session) is not the main agent acting, so it leaves
    the count alone.
    """
    if ctx.agent_id or not task_lifecycle.is_enabled():
        return None
    # A Stop block arms this reset in daemon memory, so most PostToolUse calls
    # never open task-lifecycle state. The first Stop after a daemon restart
    # begins a fresh sequence anyway, so losing the bit releases nothing early.
    claimed_initial_check = False

    def claim_initial_check(current):
        nonlocal claimed_initial_check
        if current is None:
            claimed_initial_check = True
            return "checking"
        return current

    armed = ctx.state_update_volatile(
        task_lifecycle.STOP_LOOP_GUARD_ARMED,
        claim_initial_check,
        None,
    )
    if armed is False or (armed == "checking" and not claimed_initial_check):
        return None
    try:
        task_lifecycle.TaskLifecycle(ctx=ctx).atomic_update_metadata(task_lifecycle._reset_stop_block_sequence)
    except Exception as exc:  # noqa: BLE001 - a counter reset must not break the tool
        logger.warning(f"Stop loop guard reset failed: {exc}")
    ctx.state_set_volatile(task_lifecycle.STOP_LOOP_GUARD_ARMED, False)
    return None


@app.on("PostToolUse")
def clear_ghost_tasks(ctx: EventContext) -> Optional[Dict]:
    """Detect AUTORUN_TASKS_CLEAR_STALE_TASK(N) markers in AI output and mark tasks ignored (v0.10.2)."""
    if not task_lifecycle.is_enabled():
        return None
    try:
        manager = task_lifecycle.TaskLifecycle(ctx=ctx)
        if not manager.config.ghost_clear_enabled:
            return None
    except Exception:
        return None

    matches = task_lifecycle.stale_clear_marker_ids(ctx)
    if not matches:
        return None

    blocking_ids = {str(task["id"]) for task in manager.get_incomplete_tasks(exclude_blocking=True)}
    cleared = manager.clear_stale_task_markers(matches, allowed_task_ids=blocking_ids)

    if cleared:
        ctx.add_chain_notification(
            f"Cleared stale task(s): {', '.join(f'#{c}' for c in cleared)}",
            channel="both",
        )
    return None


@app.on("PostToolUse")
def delegate_marked_tasks(ctx: EventContext) -> Optional[Dict]:
    """Apply AUTORUN_TASK_DELEGATED(N) markers the AI printed.

    Stop guidance offers delegation as the way to keep working while a subagent
    runs. It cannot offer the harness's own task tool for this: "delegated" is
    an autorun status, and Claude Code's TaskUpdate rejects the value outright.
    Parsing a printed marker works on every harness because it never touches
    the harness's tool schema.
    """
    if not task_lifecycle.is_enabled():
        return None
    try:
        manager = task_lifecycle.TaskLifecycle(ctx=ctx)
    except Exception:
        return None
    # Same routine the stop gate runs, so the two pathways cannot drift.
    manager.apply_delegation_markers(ctx)
    return None


@app.on("PreToolUse")
def enforce_task_staleness(ctx: EventContext) -> Optional[Dict]:
    """Warn-then-deny: allow with warning first, deny on second offense (v0.10.2).

    Escalation:
      reminder_count == 1 → allow(warning) — tool executes, AI sees warning
      reminder_count >= 2 → deny(instruction) — tool BLOCKED until Task tool called

    Only deny creates a durable transcript event that the AI cannot ignore.
    allow(reason) is ephemeral — visible in the moment but the AI deprioritizes
    it vs the user's task instruction. See investigation notes for evidence.

    Fires when task_staleness_enforce_next is True (set by check_task_staleness
    or remind_until_tasks_created). One-shot per crossing then resets.
    """
    if task_enforcement_is_paused(ctx):
        return None
    if not _task_staleness_applies(ctx):
        _clear_task_staleness_enforcement(ctx)
        return None
    if not _task_progress_state_get(ctx, "task_staleness_enforce_next", False):
        return None
    if not _required_task_mutation_available(ctx):
        _clear_task_staleness_enforcement(ctx)
        return None

    # Always let Task tools through and reset all counters
    if is_task_tool(_task_cli_hint(ctx), ctx.tool_name):
        _clear_task_staleness_enforcement(ctx)
        _task_progress_state_set(ctx, "task_staleness_reminder_count", 0)
        ctx.plan_task_reminder_count = 0
        return None

    # Conductor plan updates also reset counters (WOLOG)
    if is_task_update_call(ctx):
        _reset_task_progress_cadence(ctx)
        ctx.plan_task_reminder_count = 0
        return None

    # One-shot per threshold crossing.
    _clear_task_staleness_enforcement(ctx)
    reminder_count = _task_progress_state_get(
        ctx,
        "task_staleness_reminder_count",
        0,
    )

    threshold = _task_progress_state_get(
        ctx,
        "task_staleness_last_threshold",
        _task_staleness_current_threshold(ctx),
    )

    # Build context-aware instructions based on the platform's native task surface.
    instructions = _task_staleness_instructions(ctx) + task_lifecycle.task_tool_recovery_sentence(
        ctx.cli_type
    )
    agent_context = f" This reminder applies to subagent {ctx.agent_type or ctx.agent_id}." if ctx.agent_id else ""

    if reminder_count <= 1:
        # First offense: WARN — allow the tool but inject context-aware reminder
        # via reason + systemMessage (core.py:960-962 PATHWAY 1 allow path)
        # A resumed session or a new plan arms this before any threshold is crossed (0).
        overdue = f"{threshold}+ tool calls without a task update" if threshold else "your task list needs an update"
        warn_msg = (
            f"TASK UPDATE WARNING -- {overdue}. "
            "Your next action after this must be a Task tool. " + instructions + " "
            "If you do not comply, your next non-Task tool call will be blocked." + agent_context
        )
        return ctx.notice(warn_msg)
    else:
        # Second+ offense: DENY — block the tool, AI must call a Task tool first.
        # deny(reason) creates a durable transcript event the AI cannot ignore.
        deny_msg = (
            f"BLOCKED -- your {ctx.tool_name} call was not executed because your task list has not been updated despite a previous warning. " + instructions
        )
        if not ctx.plan_awaiting_planning_tasks and not ctx.plan_awaiting_execution_tasks:
            deny_msg += " Then continue your work."
        return ctx.deny(deny_msg)


# === TASK STALENESS REMINDER (v0.9, delivery fix v0.10.2) ===
#
# Uses channel="both" because PostToolUse additionalContext is broken:
#   https://github.com/anthropics/claude-code/issues/18534
# channel="both" sends to systemMessage (visible to user, may reach AI per
# https://github.com/anthropics/claude-code/issues/25987 fix) AND
# additionalContext (for when Anthropic implements it).
# Additionally sets enforce_next flag to deliver via PreToolUse allow()
# which puts the message in reason + systemMessage (core.py:960-962).


def _advance_task_progress_counter(
    ctx: EventContext,
    *,
    reset_at: int | None = None,
) -> tuple[int, bool]:
    """Atomically advance the shared no-task-update cadence.

    ``reset_at`` turns a threshold crossing into a one-winner transition, so
    concurrent hook calls cannot all emit the same periodic guidance.
    """
    outcome = {"due": False}

    def advance(current):
        count = (current or 0) + 1
        if reset_at is not None and count >= reset_at:
            outcome["due"] = True
            return 0
        return count

    count = _task_progress_state_update(
        ctx,
        "tool_calls_since_task_update",
        advance,
        0,
    )
    return count, outcome["due"]


def _reset_task_progress_cadence(ctx: EventContext) -> None:
    """Reset into the steady cadence after genuine task/plan progress."""
    _task_progress_state_set(ctx, "tool_calls_since_task_update", 0)
    _task_progress_state_set(ctx, "task_staleness_reminder_count", 0)
    _clear_task_staleness_enforcement(ctx)
    _task_progress_state_set(ctx, "task_staleness_last_threshold", 0)
    _task_progress_state_set(
        ctx,
        "task_staleness_initial_checkpoint_complete",
        True,
    )


@app.on("SessionStart")
def initialize_task_staleness_cadence(ctx: EventContext) -> None:
    """Start a new initial phase without disturbing resume/compact state."""
    if ctx.source not in {"startup", "clear"}:
        return None
    session_id = task_lifecycle.task_progress_state_session_id(ctx)
    stored = get_session_manager().read_fields(
        session_id, timeout=state_lock_timeout(ctx)
    )
    for name, initial in (
        ("tool_calls_since_task_update", 0),
        ("task_staleness_reminder_count", 0),
        ("task_staleness_last_threshold", 0),
        ("task_staleness_initial_checkpoint_complete", False),
    ):
        if name in stored:
            _task_progress_state_set(ctx, name, initial)
        else:
            # An absent checkpoint already has this default after restart.
            ctx.state_set_volatile(name, initial, session_id=session_id)
    _clear_task_staleness_enforcement(ctx)
    return None


@app.on("PostToolUse")
def check_task_staleness(ctx: EventContext) -> Optional[Dict]:
    """Inject reminder when AI hasn't updated tasks recently (v0.9).

    Bypass for Gemini CLI: Gemini uses Conductor (markdown-based) rather than
    native tool calls for task tracking.
    """
    if platform_for(ctx.cli_type).aggregates_conductor_tasks:
        return None

    if not _task_staleness_applies(ctx):
        _clear_task_staleness_enforcement(ctx)
        return None

    pause_guidance = task_pause_guidance(
        ctx,
        periodic_recovery_only=True,
    )
    if pause_guidance:
        if is_task_update_call(ctx):
            _reset_task_progress_cadence(ctx)
            return None
        threshold = _task_staleness_current_threshold(ctx)
        _count, guidance_due = _advance_task_progress_counter(
            ctx,
            reset_at=threshold,
        )
        if guidance_due:
            _task_progress_state_set(
                ctx,
                "task_staleness_initial_checkpoint_complete",
                True,
            )
            ctx.add_chain_notification(pause_guidance, channel="both")
        return None

    # Finite/count-only pauses suppress ordinary staleness reminders. Only an
    # indefinite reason pause receives the periodic recovery guidance above.
    if task_enforcement_is_paused(ctx):
        return None

    if not ctx.task_staleness_enabled:
        return None

    # Reset counter when AI actively manages tasks; skip increment.
    if is_task_update_call(ctx):
        _reset_task_progress_cadence(ctx)
        return None

    threshold = _task_staleness_current_threshold(ctx)
    count, due = _advance_task_progress_counter(ctx, reset_at=threshold)
    if not due:
        # Preserve one early durable checkpoint without returning to a write on
        # every fifth call. A daemon restart can replay at most the remaining
        # phase span, while ordinary calls stay on volatile daemon state.
        if count == min(5, threshold) and ctx.uses_volatile_store:
            # Only worth writing when the counter lives in daemon memory. With
            # no store the advance above already wrote durably, and repeating
            # it here is a blind set of a field other processes are
            # incrementing: one that had already crossed the boundary and
            # reset to 0 was pushed back to this count, so the next process
            # crossed the same boundary again and the "exactly one reminder"
            # guarantee failed -- three of eight processes emitted it.
            _task_progress_state_set(
                ctx,
                "tool_calls_since_task_update",
                count,
            )
        return None

    # Crossing the initial checkpoint enters the steady phase even if the AI
    # ignores the reminder. The next crossing is therefore subsequent calls
    # later, not another initial-interval loop.
    _task_progress_state_set(
        ctx,
        "task_staleness_initial_checkpoint_complete",
        True,
    )
    _task_progress_state_set(ctx, "task_staleness_last_threshold", threshold)

    if resolve_conversation_role(ctx) == "fork":
        # A fork answers a side question with history it did not create: offer
        # a task list, never order one and never arm the PreToolUse denial.
        ctx.add_chain_notification(
            f"This conversation is a fork and has run {threshold}+ tool calls with no "
            "task update. Track work in tasks only if you take on work here.",
            channel="both",
        )
        return None

    no_tasks = False
    waiting_summary = ""
    if task_lifecycle.is_enabled():
        try:
            manager = task_lifecycle.TaskLifecycle(ctx=ctx)
            unfinished, waiting_summary = manager.task_staleness_state()
            no_tasks = not unfinished
        except Exception:
            pass  # Fail-open — skip lifecycle check on error

    required_roles = _required_task_roles(no_tasks=no_tasks)
    if not task_enforcement_capability_available(
        ctx.cli_type,
        ctx.task_tool_evidence,
        required_roles,
    ):
        _clear_task_staleness_enforcement(ctx)
        return None

    if waiting_summary:
        # Waiting work is tracked work. Remind the agent to claim or add the
        # work it is doing, but do not force duplicate tasks or deny its next
        # tool while every existing row is parked.
        _task_progress_state_set(ctx, "task_staleness_reminder_count", 0)
        _clear_task_staleness_enforcement(ctx)
        ctx.add_chain_notification(
            _task_staleness_waiting_notification(
                ctx,
                threshold,
                waiting_summary,
            ),
            channel="both",
        )
        return None

    reminder_count = _task_progress_state_update_durable(
        ctx,
        "task_staleness_reminder_count",
        lambda current: (current or 0) + 1,
        0,
    )

    # Set enforce flag on EVERY threshold crossing so the next PreToolUse
    # injects the reminder via allow(reason) — a secondary delivery path.
    # PostToolUse additionalContext is broken (https://github.com/anthropics/claude-code/issues/18534)
    # so we also deliver via PreToolUse allow which sets reason + systemMessage.
    _task_progress_state_set(ctx, "task_staleness_enforce_next", True)

    # 2-level escalation: REQUIRED (1st) then OVERDUE (2nd+). No 3rd level —
    # the PreToolUse deny at step 2 IS the enforcement (warn-then-deny).
    msg = _task_staleness_notification(
        ctx,
        threshold,
        overdue=reminder_count >= 2,
        no_tasks=no_tasks,
    ) + task_lifecycle.task_tool_recovery_sentence(ctx.cli_type)

    # Also send via systemMessage as secondary channel (may reach AI if #25987 is fixed)
    ctx.add_chain_notification(msg, channel="both")
    return None


# === TASK CREATION REMINDER (v0.10, delivery fix v0.10.2) ===
#
# Same dual delivery as check_task_staleness: channel="both" (PostToolUse) +
# enforce_next flag (PreToolUse allow). See SDK bug references above.


@app.on("PostToolUse")
def remind_until_tasks_created(ctx: EventContext) -> Optional[Dict]:
    """Inject reminder until AI creates tasks after plan start or acceptance (v0.10).

    Two independent flags (set by plan commands and detect_plan_approval):
    - plan_awaiting_planning_tasks: cleared on first TaskCreate
    - plan_awaiting_execution_tasks: cleared on first TaskCreate

    Delivery: channel="both" (PostToolUse) + enforce_next (PreToolUse allow).
    PostToolUse additionalContext is broken in Claude Code SDK:
    https://github.com/anthropics/claude-code/issues/18534

    Fires on EVERY PostToolUse until TaskCreate is detected.
    """
    if task_enforcement_is_paused(ctx):
        return None
    if not task_enforcement_capability_available(
        ctx.cli_type,
        ctx.task_tool_evidence,
        TASK_CREATE_CAPABILITY_ROLES,
    ):
        _clear_task_staleness_enforcement(ctx)
        return None
    awaiting_planning = ctx.plan_awaiting_planning_tasks
    awaiting_execution = ctx.plan_awaiting_execution_tasks

    if not awaiting_planning and not awaiting_execution:
        return None

    # Native task/checklist progress clears the active flag and resets escalation.
    if is_task_progress_tool(_task_cli_hint(ctx), ctx.tool_name):
        if awaiting_planning:
            ctx.plan_awaiting_planning_tasks = False
        if awaiting_execution:
            ctx.plan_awaiting_execution_tasks = False
        ctx.plan_task_reminder_count = 0
        _clear_task_staleness_enforcement(ctx)
        return None

    # DRY helper selects message based on flags (execution priority over planning)
    msg = _get_task_creation_reminder(ctx)
    if msg:
        count = (ctx.plan_task_reminder_count or 0) + 1
        ctx.plan_task_reminder_count = count
        if count >= 1:
            # Deliver via PreToolUse on the very next tool call.
            # PostToolUse systemMessage is ephemeral — AI ignores it.
            # PreToolUse allow(reason) or deny(reason) is the only reliable path.
            _task_progress_state_set(ctx, "task_staleness_enforce_next", True)
        # channel="both": systemMessage + additionalContext (SDK #18534 workaround)
        ctx.add_chain_notification(msg, channel="both")
    return None


@app.command("/ar:cache")
def handle_cache(ctx: EventContext) -> "str | CommandReply":
    """Dispatch `/ar:cache` subcommands (on/off/set/ok/no/status).

    Reuses `scoped_allow.parse_scope_args` for `5m|5|perm` grammar; see
    `cache_guard.cache_command` and plan §6.5.1.
    """
    return _cache_ok_sends_held_prompt(ctx, _command_line_arguments(ctx))


def _cache_ok_sends_held_prompt(ctx: EventContext, tail: str) -> "str | CommandReply":
    """Run `/ar:cache <tail>`; a plain `ok` with a prompt held sends that prompt.

    On Claude Code a typed command is itself a model request, so `ok` used to
    cost one request that answered the command and a second for the resend.
    Now the held prompt rides on the `ok` request as the user's message, and
    the single-use grant is not stored: this request spends it. An `ok` with
    a count or duration still stores the grant it names.
    """
    words = tail.split()
    if [w.lower() for w in words[:1]] == ["ok"]:
        from .cache_guard import CacheGuard

        try:
            parse_scope_args(" ".join(words[1:]) or None)
        except ValueError:
            return _run_cache_command(ctx, tail)  # says what is wrong; the prompt stays held
        held = CacheGuard.from_ctx(ctx).take_held_prompt(ctx)
        if held is not None:
            if len(words) > 1:
                _run_cache_command(ctx, tail)
            return CommandReply(
                shown="ar:cache ok: sending the held prompt in place of this command.",
                for_ai=(
                    "The user approved sending the prompt that ar:cache held. Answer it as the "
                    "user's message for this turn; the /ar:cache command needs no reply.\n\n"
                    f"<held-prompt>\n{held}\n</held-prompt>"
                ),
            )
    return _run_cache_command(ctx, tail)


def _run_cache_command(ctx: EventContext, tail: str) -> str:
    """Run `/ar:cache <tail>`, refreshing the daemon cache of the session it writes."""
    from .cache_guard import cache_command, cache_scope_session

    return ctx.state_synchronize(
        lambda: cache_command(tail, ctx.session_id, ctx.cli_type),
        session_id=cache_scope_session(tail, ctx.session_id),
    )


def _task_prompts(ctx: EventContext, arguments: tuple[str, ...]) -> str:
    """Show or configure task-staleness prompting.

    Usage:
      ar:task prompts          — show prompting status
      ar:task prompts on       — enable reminders
      ar:task prompts off      — disable reminders
      ar:task prompts <number> — set both thresholds (fixed cadence)
      ar:task prompts initial <number>
      ar:task prompts subsequent <number>
      ar:task prompts scope all|user|subagent
    """
    arg = arguments[0].strip().lower() if arguments else ""

    def reset_counter(*, initial_phase: bool | None = None) -> None:
        _task_progress_state_set(ctx, "tool_calls_since_task_update", 0)
        _task_progress_state_set(ctx, "task_staleness_reminder_count", 0)
        _clear_task_staleness_enforcement(ctx)
        _task_progress_state_set(ctx, "task_staleness_last_threshold", 0)
        if initial_phase is not None:
            _task_progress_state_set(
                ctx,
                "task_staleness_initial_checkpoint_complete",
                not initial_phase,
            )

    if arg == "on":
        ctx.task_staleness_enabled = True
        reset_counter()
        initial, subsequent = _task_staleness_thresholds(ctx)
        return f"Task staleness reminders enabled (initial={initial}, subsequent={subsequent}, scope={_task_staleness_scope(ctx)})."
    elif arg == "off":
        ctx.task_staleness_enabled = False
        return "Task staleness reminders disabled."
    elif arg.isdigit() and int(arg) >= 1:
        value = int(arg)
        ctx.task_staleness_threshold = value
        ctx.task_staleness_initial_threshold = value
        ctx.task_staleness_subsequent_threshold = value
        reset_counter()
        return f"Task staleness fixed cadence set to {arg} tool calls."
    elif arg in {"initial", "subsequent"}:
        value_text = arguments[1].strip() if len(arguments) > 1 else ""
        if not value_text.isdigit() or int(value_text) < 1:
            example = format_command_for_cli(f"/ar:task prompts {arg} 25", ctx.cli_type)
            return f"Invalid {arg} threshold {value_text!r}. Use a positive integer (e.g. {example})."
        value = int(value_text)
        if arg == "initial":
            ctx.task_staleness_initial_threshold = value
            reset_counter(initial_phase=True)
        else:
            ctx.task_staleness_subsequent_threshold = value
            reset_counter()
        return f"Task staleness {arg} threshold set to {value} tool calls."
    elif arg == "scope":
        value_text = arguments[1].strip().lower() if len(arguments) > 1 else ""
        scope = _TASK_STALENESS_SCOPE_ALIASES.get(value_text)
        if scope not in _TASK_STALENESS_AGENT_SCOPES:
            return "Invalid task reminder scope. Use all, user, or subagent."
        ctx.task_staleness_agent_scope = scope
        reset_counter()
        return f"Task staleness agent scope set to {scope}."
    elif arg:
        # Catches: "0", negative numbers like "-5", non-numeric strings
        return f"Invalid task prompt setting '{arg}'. Use on, off, a positive fixed threshold, initial N, subsequent N, or scope all|user|subagent."
    else:
        enabled = ctx.task_staleness_enabled
        count = _task_progress_state_get(
            ctx,
            "tool_calls_since_task_update",
            0,
        )
        initial, subsequent = _task_staleness_thresholds(ctx)
        threshold = _task_staleness_current_threshold(ctx)
        phase = (
            "subsequent"
            if threshold == subsequent
            and bool(
                _task_progress_state_get(
                    ctx,
                    "task_staleness_initial_checkpoint_complete",
                    False,
                )
            )
            else "initial"
        )

        lines = []

        # Show actual task summary if task lifecycle is enabled
        if task_lifecycle.is_enabled():
            try:
                manager = task_lifecycle.TaskLifecycle(ctx=ctx)
                tasks = manager.tasks
                if tasks:
                    by_status = {}
                    for t in tasks.values():
                        s = t["status"]
                        by_status[s] = by_status.get(s, 0) + 1

                    status_icons = {
                        "completed": "done",
                        "in_progress": "active",
                        "pending": "pending",
                        "paused": "paused",
                        "deleted": "deleted",
                        "ignored": "ignored",
                    }
                    order = ["in_progress", "pending", "completed", "paused", "deleted", "ignored"]
                    status_parts = [
                        f"{by_status[s]} {status_icons.get(s, s)}"
                        for s in order + sorted(set(by_status) - set(order))
                        if by_status.get(s)
                    ]

                    lines.append(f"Tasks: {len(tasks)} total ({', '.join(status_parts)})")

                    incomplete = manager.get_incomplete_tasks(exclude_blocking=True)
                    unfinished = [
                        task
                        for task in tasks.values()
                        if task_lifecycle.task_status_is_unfinished(task["status"])
                    ]
                    if incomplete:
                        for t in incomplete[:5]:
                            tid = t["id"]
                            subj = t["subject"]
                            st = t["status"]
                            icon = {"in_progress": ">>", "pending": ".."}.get(st, "??")
                            lines.append(f"  {icon} #{tid}: {subj} ({st})")
                        if len(incomplete) > 5:
                            lines.append(f"  ... and {len(incomplete) - 5} more (/ar:task for full list)")
                    waiting = manager.waiting_summary()
                    lines.extend(f"  {line}" for line in waiting)
                    if not unfinished:
                        lines.append("  All tasks completed or dismissed!")
                else:
                    lines.append("Tasks: none tracked")
            except Exception:
                lines.append("Tasks: unavailable (lifecycle error)")

        lines.append(
            f"Staleness reminders: {'on' if enabled else 'off'} "
            f"({count}/{threshold} tool calls, phase={phase}, "
            f"initial={initial}, subsequent={subsequent}, "
            f"scope={_task_staleness_scope(ctx)}, "
            f"agent={_task_staleness_agent_kind(ctx)})"
        )
        cfg = task_lifecycle.TaskLifecycleConfig.load()
        ghost_state = "on" if cfg.ghost_clear_enabled else "off"
        lines.append(f"Stale-task clear: {ghost_state}")

        # Superset Capability: Gemini-specific hints for task management
        if platform_for(ctx.cli_type).aggregates_conductor_tasks:
            lines.append("\n💡 Gemini Note: Tasks are natively managed via the Conductor extension.")
            lines.append("   Use /conductor:status to see full track details.")

        command = format_command_for_cli(
            "/ar:task prompts on|off|<fixed-count>|initial N|subsequent N|scope all|user|subagent",
            ctx.cli_type,
        )
        lines.append(f"Usage: {command}")
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class TaskCommand:
    operation: str
    arguments: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TaskPauseArguments:
    scope: ScopeSpec
    reason: str


def _parse_task_command(arguments: str) -> TaskCommand:
    """Parse the words after /ar:task (or /ar:tasks) on the command's line.

    Whitespace words, not shlex: operations, ids, counts and durations need
    no quoting, and a free-text reason ("Let's discuss the release") is kept
    as typed instead of failing on, or silently eating, its apostrophes.
    """
    parts = arguments.split()
    operation = parts[0].lower() if parts else "status"
    return TaskCommand(operation, tuple(parts[1:]))


def _parse_task_pause_arguments(
    arguments: tuple[str, ...],
    *,
    bare_default_scope: ScopeSpec,
    reason_only_default_scope: ScopeSpec,
) -> TaskPauseArguments:
    remaining = list(arguments)
    scope_tokens: list[str] = []
    while remaining and looks_like_scope(remaining[0]):
        scope_tokens.append(remaining.pop(0))
    if remaining and re.match(r"^[+-]\d", remaining[0]):
        raise ValueError(
            f"invalid count or duration {remaining[0]!r}; pass a positive logical Stop count, a duration such as 5m, or start the reason with a word"
        )
    default_scope = reason_only_default_scope if remaining and not scope_tokens else bare_default_scope
    scope = parse_scope_tokens(
        scope_tokens,
        default_scope=default_scope,
        count_unit="logical Stop",
    )
    return TaskPauseArguments(scope=scope, reason=" ".join(remaining))


def _task_pause(ctx: EventContext, arguments: tuple[str, ...]) -> str:
    config = task_lifecycle.TaskLifecycleConfig.load()
    parsed = _parse_task_pause_arguments(
        arguments,
        bare_default_scope=ScopeSpec(
            ttl_seconds=config.task_pause_default_ttl_seconds,
        ),
        reason_only_default_scope=ScopeSpec(),
    )
    activate_task_pause(
        ctx,
        scope=parsed.scope,
        reason=parsed.reason,
    )
    resume_command = format_command_for_cli("/ar:task resume", ctx.cli_type)
    return f"{task_pause_status(ctx)}\nUse {resume_command} to resume explicitly."


def _task_resume(ctx: EventContext, arguments: tuple[str, ...]) -> str:
    if arguments:
        command = format_command_for_cli("/ar:task resume", ctx.cli_type)
        return f"❌ task resume accepts no values; pass only {command}"
    if resume_task_pause(ctx):
        return "▶️ Task enforcement resumed."
    return "▶️ Task enforcement is already active."


def _task_recovery(ctx: EventContext, arguments: tuple[str, ...]) -> str:
    cfg = task_lifecycle.TaskLifecycleConfig.load()
    operation = arguments[0].lower() if arguments else "status"
    if operation == "on" and len(arguments) == 1:
        cfg.ghost_clear_enabled = True
        cfg.save()
        return "Task recovery: enabled."
    if operation == "off" and len(arguments) == 1:
        cfg.ghost_clear_enabled = False
        cfg.save()
        return "Task recovery: disabled."
    if operation != "status" or len(arguments) > 1:
        command = format_command_for_cli(
            "/ar:task recovery status|on|off",
            ctx.cli_type,
        )
        return f"❌ Unknown recovery values; pass {command}"
    enabled = "on" if cfg.ghost_clear_enabled else "off"
    return f"Task recovery: {enabled}. The stale-clear marker works from the first Stop block."


def _task_status(ctx: EventContext, arguments: tuple[str, ...]) -> str:
    if arguments:
        command = format_command_for_cli("/ar:task status", ctx.cli_type)
        return f"❌ task status accepts no values; pass only {command}"
    return f"{task_pause_status(ctx)}\n{_task_prompts(ctx, ())}"


_TASK_OPERATIONS: dict[
    str,
    Callable[[EventContext, tuple[str, ...]], str],
] = {
    "status": _task_status,
    "pause": _task_pause,
    "resume": _task_resume,
    "ignore": _task_ignore,
    "prompts": _task_prompts,
    "recovery": _task_recovery,
}


@app.command("/ar:task", "/ar:tasks")
def handle_task_command(ctx: EventContext) -> str:
    """Dispatch the singular/plural task command family."""
    try:
        command = _parse_task_command(_command_line_arguments(ctx))
        operation = command.operation
        arguments = command.arguments
        # Preserve established spellings while routing them through the new
        # focused handlers.
        if operation in {"on", "off"} or operation.isdecimal():
            operation, arguments = "prompts", (command.operation, *arguments)
        elif operation in {"stale", "ghost"}:
            operation = "recovery"
        handler = _TASK_OPERATIONS.get(operation)
        if handler is None:
            accepted = ", ".join(_TASK_OPERATIONS)
            return f"❌ Invalid or unknown task operation {command.operation!r}; pass one of: {accepted}"
        return handler(ctx, arguments)
    except (TaskPauseIdentityError, SessionPersistenceError, ValueError) as exc:
        logger.warning("Task command failed: %s", exc)
        return f"❌ {exc}"


# === STOP HOOK HANDLERS ===


@app.on("Stop")
def autorun_injection(ctx: EventContext) -> Optional[Dict]:
    """
    Sophisticated three-stage autorun with alternating recovery behavior.

    Stage Flow:
    1. STAGE_1 -> stage1_message -> STAGE_2
    2. STAGE_2 -> stage2_message -> STAGE_2_COMPLETED
    3. STAGE_2_COMPLETED -> countdown -> stage3_message -> Complete
    """
    if not ctx.autorun_active:
        return None
    if task_pause_allows_stop(ctx):
        return ctx.allow()

    result = ctx.tool_result or ""
    transcript = ctx.transcript.text
    combined = result + transcript
    stage = ctx.autorun_stage

    # === EMERGENCY STOP CHECK (Bug #6 Fix) ===
    # CRITICAL: Emergency stop must immediately halt autorun
    # Without this check, emergency_stop string is recognized by is_premature_stop()
    # but doesn't actually stop the system - it falls through to fallback injection.
    if CONFIG["emergency_stop"] in combined:
        ctx.autorun_active = False
        ctx.autorun_stage = EventContext.STAGE_INACTIVE
        return None  # Allow Claude to stop - emergency protocol triggered

    # Track hook calls for countdown
    ctx.hook_call_count = (ctx.hook_call_count or 0) + 1

    # === STAGE 1: Initial work ===
    if stage == EventContext.STAGE_1:
        if CONFIG["stage1_message"] in combined:
            ctx.autorun_stage = EventContext.STAGE_2
            msg = f"STAGE 2: {CONFIG['stage2_instruction']}. Output **{CONFIG['stage2_message']}** when complete."
            return ctx.continue_running(msg)

        # Bug #7 Fix: Warn about premature stage2_message
        if CONFIG["stage2_message"] in combined:
            return ctx.continue_running(f"Complete Stage 1 first. Output **{CONFIG['stage1_message']}** when Stage 1 is done.")

        if CONFIG["stage3_message"] in combined:
            return ctx.continue_running(f"Complete Stage 1 first. Output **{CONFIG['stage1_message']}** when done.")

        if is_premature_stop(ctx):
            ctx.recheck_count = (ctx.recheck_count or 0) + 1
            return ctx.continue_running(build_injection_prompt(ctx))

    # === STAGE 2: Critical evaluation ===
    elif stage == EventContext.STAGE_2:
        if CONFIG["stage2_message"] in combined:
            ctx.autorun_stage = EventContext.STAGE_2_COMPLETED
            ctx.hook_call_count = -1  # Bug #8 Fix: Reset to -1 so next increment makes it 0
            remaining = CONFIG.get("stage3_countdown_calls", 3)
            return ctx.continue_running(f"Stage 2 complete. Continue for {remaining} more cycles before Stage 3.")

        # Bug #7 Fix: Warn about regression to stage1_message
        if CONFIG["stage1_message"] in combined:
            return ctx.continue_running(f"Already in Stage 2. Continue with critical evaluation. Output **{CONFIG['stage2_message']}** when complete.")

        if CONFIG["stage3_message"] in combined:
            return ctx.continue_running(f"Complete Stage 2 first. Output **{CONFIG['stage2_message']}** when done.")

        if is_premature_stop(ctx):
            return ctx.continue_running(f"Continue Stage 2: {CONFIG['stage2_instruction']}. Output **{CONFIG['stage2_message']}** when complete.")

    # === STAGE 2 COMPLETED: Countdown to stage 3 ===
    elif stage == EventContext.STAGE_2_COMPLETED:
        countdown_max = CONFIG.get("stage3_countdown_calls", 3)
        remaining = countdown_max - ctx.hook_call_count

        if CONFIG["stage3_message"] in combined:
            if remaining > 0:
                ctx.autorun_stage = EventContext.STAGE_2
                return ctx.continue_running(f"Too early for Stage 3. Continue Stage 2: {CONFIG['stage2_instruction']}")
            else:
                ctx.autorun_active = False
                ctx.autorun_stage = EventContext.STAGE_INACTIVE
                return None  # Allow Claude to stop

        if remaining > 0:
            if ctx.hook_call_count % 2 == 0:
                return ctx.continue_running(f"Stage 3 countdown: {remaining} calls remaining. Continue evaluation.")
            else:
                ctx.recheck_count = (ctx.recheck_count or 0) + 1
                return ctx.continue_running(build_injection_prompt(ctx))
        else:
            return ctx.continue_running(get_stage3_instructions(ctx))

    # Fallback
    ctx.recheck_count = (ctx.recheck_count or 0) + 1
    return ctx.continue_running(build_injection_prompt(ctx))


# === SCOPED ALLOW CLEANUP (SessionStart) ===


@app.on("SessionStart")
def cleanup_expired_allows(ctx: EventContext) -> None:
    """Purge expired scoped allows on session start (lazy GC)."""
    for scope_name in ("session", "global"):
        accessor = ScopeAccessor(ctx, scope_name)
        _drop_expired_allows(accessor, accessor.get_allowed())
    # Also purge expired cache_guard overrides — same lifecycle, same GC point.
    try:
        from .cache_guard import purge_stale_overrides

        purge_stale_overrides(ctx.session_id, ctx=ctx)
    except Exception:
        pass  # fail-open; GC must never block session-start
    return None


# === CACHE GUARD — memo invalidation on compaction/session-start events ===
#
# Claude Code: fires PreCompact before, PostCompact after, and SessionStart
# (matcher=compact) after a compaction. Gemini CLI: fires PreCompress
# (advisory) + SessionStart. Routing every one of these through
# CacheGuard.on_compaction_event ensures the 2-second `cache/last_usage` memo
# can't serve stale data from before a compaction.
#
# All handlers catch exceptions — cache guard failures must never block a
# legitimate session-start flow (that would be worse than the staleness they
# protect against).


def _cache_guard_invalidate(ctx: EventContext, event_name: str) -> None:
    try:
        from .cache_guard import CacheGuard

        CacheGuard.from_ctx(ctx).on_compaction_event(
            event_name, ctx
        )
    except Exception:
        pass


@app.on("SessionStart")
def cache_guard_on_sessionstart(ctx: EventContext) -> None:
    _cache_guard_invalidate(ctx, "SessionStart")
    return None


@app.on("PreCompact")
def cache_guard_on_precompact(ctx: EventContext) -> Optional[Dict]:
    """Drop the usage memo, then hold a manual `/compact` on an expired cache."""
    _cache_guard_invalidate(ctx, "PreCompact")
    try:
        from .cache_guard import CacheGuard

        return CacheGuard.from_ctx(ctx).check_compact_after_expiry(ctx)
    except Exception as exc:
        # Fail open: a compaction is never stopped because the check broke.
        logger.warning(f"Cache guard compact check failed open: {exc}")
        return None


@app.on("PostCompact")
def cache_guard_on_postcompact(ctx: EventContext) -> None:
    _cache_guard_invalidate(ctx, "PostCompact")
    forget_message_deliveries(ctx)
    return None


@app.on("PreCompress")
def cache_guard_on_precompress(ctx: EventContext) -> None:
    # Gemini CLI equivalent of PreCompact (advisory — cannot block).
    _cache_guard_invalidate(ctx, "PreCompress")
    forget_message_deliveries(ctx)
    return None


# ============================================================================
# PLAN MANAGEMENT PLUGIN
# ============================================================================


def _make_plan_handler(skill_name: str):
    """
    Factory: Generate a plan command handler that returns the skill's guidance.

    The plan procedures live in `skills/<name>/SKILL.md` so every harness that
    reads ~/.agents/skills can load them; autorun still answers the command
    itself so the guidance arrives on harnesses that never see the skill.

    Args:
        skill_name: Skill directory name, e.g. "plannew"

    Returns:
        Callable: Handler function returning the skill body
    """

    def handler(ctx: EventContext) -> str:
        from .resources import get_skills_dir

        md_path = get_skills_dir() / skill_name / "SKILL.md"

        # Set plan_active and task creation nag for all plan commands.
        ctx.plan_active = True
        arguments = ctx.command_arguments
        # One plan key, shared with task linkage and plan approval. planprocess
        # writes it even when empty: an explicit process command with no path
        # must not inherit a stale key from an unrelated earlier plan command,
        # while the other plan commands leave a key already in flight alone.
        if arguments or skill_name == "planprocess":
            ctx.plan_arguments = arguments
        if skill_name == "planprocess":
            ctx.autorun_active = True
            ctx.autorun_stage = EventContext.STAGE_1
            ctx.autorun_task = f"Execute plan {arguments}" if arguments else "Execute the approved plan"
            ctx.autorun_mode = "standard"
            ctx.recheck_count = 0
            ctx.hook_call_count = 0
            ctx.plan_awaiting_execution_tasks = True
        # Only nag for planning tasks if none exist yet (prevents false positives
        # when /ar:planrefine runs after tasks were already created)
        has_tasks = False
        if task_lifecycle.is_enabled():
            try:
                has_tasks = len(task_lifecycle.TaskLifecycle(ctx=ctx).tasks) > 0
            except Exception:
                pass
        can_create_tasks = task_enforcement_capability_available(
            ctx.cli_type,
            ctx.task_tool_evidence,
            TASK_CREATE_CAPABILITY_ROLES,
        )
        ctx.plan_awaiting_planning_tasks = (
            can_create_tasks and skill_name != "planprocess" and not has_tasks
        )
        if not can_create_tasks:
            ctx.plan_awaiting_execution_tasks = False
            _clear_task_staleness_enforcement(ctx)

        if not md_path.exists():
            return f"❌ Error: plan skill not found: {skill_name}"

        try:
            # Body only: the frontmatter is catalog metadata for the harness,
            # not instructions for the model.
            from .command_docs import split_frontmatter

            _frontmatter, body = split_frontmatter(
                md_path.read_text(encoding="utf-8"), source=str(md_path)
            )
            if not arguments:
                return body
            return (
                f"{body}\n\n## Current invocation\n\n"
                "Apply this procedure to the user-supplied argument string "
                f"below:\n\n{json.dumps(arguments, ensure_ascii=False)}"
            )
        except Exception as e:
            return f"❌ Error reading plan skill: {e}"

    return handler


# Data-driven registration: each plan command reaches the skill that carries
# the procedure.
_PLAN_SKILLS = {
    "NEW_PLAN": "plannew",
    "REFINE_PLAN": "planrefine",
    "UPDATE_PLAN": "planupdate",
    "PROCESS_PLAN": "planprocess",
}

for plan_type, skill in _PLAN_SKILLS.items():
    _INTERNAL_COMMANDS[plan_type] = app.command(f"/ar:{skill}", starts_agent_turn=True)(
        _make_plan_handler(skill)
    )


def _register_command_mappings() -> None:
    """Register every slash spelling CONFIG["command_mappings"] gives an internal id.

    This is the only way an internal id is reached, so a spelling a user adds
    in autorun.config.json still works while the bare id stays unmatched.
    """
    for spelling, internal_id in CONFIG["command_mappings"].items():
        handler = _INTERNAL_COMMANDS.get(internal_id)
        if handler and spelling.startswith("/") and spelling not in app.command_handlers:
            app.command(spelling, starts_agent_turn=command_starts_agent_turn(handler))(handler)


_register_command_mappings()


# === DEFERRED ALLOWED-STOP NOTICES ===


@app.on("SessionStart")
@app.on("UserPromptSubmit")
@app.on("BeforeModel")
def deliver_deferred_stop_notice(ctx: EventContext) -> Optional[Dict]:
    """Deliver one notice at a native context-injection point, exactly once."""
    platform = platform_for(ctx.cli_type)
    if ctx.event not in platform.deferred_stop_notice_events:
        return None
    notice = ctx.pop_deferred_stop_notice()
    if not notice:
        return None
    # UserPromptSubmit's default response must still run the cache warning;
    # its eventual response merges chain notifications. These lifecycle events
    # have no later generic responder, so serialize the notice directly.
    if ctx.event == "UserPromptSubmit":
        ctx.add_chain_notification(notice, channel="both")
        return None
    return ctx.respond("allow", notice)


# === CACHE GUARD — prompt-time expiry check ===
#
# Registered last on UserPromptSubmit on purpose: the chain stops at the
# first handler that returns a response, and this one returns one whenever
# the cache has expired. Every handler that records state on a new prompt
# (task_lifecycle's reset_stop_sequence_on_user_prompt) must run before it;
# tests/test_cache_expiry_at_prompt.py asserts it stays last.


@app.on("UserPromptSubmit")
def cache_guard_prompt_after_expiry(ctx: EventContext) -> Optional[Dict]:
    """Stop or warn before a prompt re-writes an expired prompt cache.

    Registered commands and prompts resolve_prompt_author does not credit
    to the user pass untouched. An unmarked prompt may still be automated.
    """
    if app._find_command((ctx.prompt or "").strip(), ctx.cli_type) is not None:
        return None
    if resolve_prompt_author(ctx) != "user":
        return None
    try:
        from .cache_guard import CacheGuard

        return CacheGuard.from_ctx(ctx).check_prompt_after_expiry(ctx)
    except Exception as exc:
        # Fail open: a prompt is never stopped because the check broke.
        logger.warning(f"Cache guard prompt check failed open: {exc}")
        return None
