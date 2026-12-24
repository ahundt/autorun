"""A desktop notification shortly before an idle session's prompt cache expires.

`/compact` is cheap while the cache is alive and costs a full re-send after,
and no Claude Code hook can start one, so the person has to be told in time.
The daemon passes every hook event to `IdleSessions.observe` and calls
`IdleSessions.notify_due` from its 60-second watchdog.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import PurePath
from typing import TYPE_CHECKING, Callable

from .cache_guard import CacheGuard, token_words
from .core import resolve_prompt_author
from .logging_utils import get_logger
from .platforms import format_commands_for_cli

if TYPE_CHECKING:
    from .core import EventContext

logger = get_logger(__name__)

_MAX_SESSIONS = 512  # shortcut: least recently used dropped; raise if one daemon serves more
_COMPACT_COMMANDS = {"gemini": "/compress", "qwen": "/compress"}


class IdleSessions:
    """Sessions waiting for their user, and when each needs its notification.

    shortcut: in memory only, so a daemon restart forgets the sessions that
    are idle at that moment; persist if restarts become routine.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # session id -> (its Stop context, wall-clock time to look at it again)
        self._idle: "OrderedDict[str, tuple[EventContext, float]]" = OrderedDict()
        # Sessions a person has typed in. One driven only by other agents or a
        # schedule has nobody to run /compact.
        self._typed_in: "OrderedDict[str, None]" = OrderedDict()

    def observe(self, ctx: EventContext, *, is_command: bool) -> None:
        """Start the wait at Stop; end it when the session does anything else."""
        if ctx.agent_id:
            return  # a subagent's event says nothing about the conversation
        sid = ctx.session_id
        with self._lock:
            if ctx.event == "UserPromptSubmit":
                if resolve_prompt_author(ctx) == "user":
                    self._keep_newest(self._typed_in, sid, None)
                if is_command:
                    return  # answered without the model on most harnesses
            if ctx.event == "Stop" and sid in self._typed_in:
                self._keep_newest(self._idle, sid, (ctx, 0.0))
                return
            self._idle.pop(sid, None)
            if ctx.event == "SessionStart" and ctx.source == "clear" and ctx.harness_pid:
                # /clear starts a new id in the same process; the old
                # conversation is no longer on screen.
                for other, (old, _) in list(self._idle.items()):
                    if old.harness_pid == ctx.harness_pid and old.cli_type == "claude":
                        del self._idle[other]

    @staticmethod
    def _keep_newest(kept: OrderedDict, key: str, value) -> None:
        kept[key] = value
        kept.move_to_end(key)
        while len(kept) > _MAX_SESSIONS:
            kept.popitem(last=False)

    def notify_due(self, pid_exists: Callable[[int], bool]) -> None:
        """Notify for each session whose cache is about to expire, once per response."""
        now = time.time()
        with self._lock:
            due = [(sid, ctx) for sid, (ctx, at) in self._idle.items() if at <= now]
        for sid, ctx in due:
            try:
                look_again = self._check(ctx, pid_exists)
            except Exception as exc:
                logger.warning("Cache expiry reminder skipped for %s: %s", sid, exc)
                look_again = None
            with self._lock:
                current = self._idle.get(sid)
                if current is None or current[0] is not ctx:
                    continue  # the session moved on meanwhile
                if look_again is None:
                    del self._idle[sid]
                else:
                    self._idle[sid] = (ctx, now + look_again)

    @staticmethod
    def _check(ctx: EventContext, pid_exists: Callable[[int], bool]) -> "float | None":
        """Seconds until the next look, or None when this wait is over."""
        # A closed session has nothing to compact. A harness whose hooks run
        # under a short-lived process looks closed too and gets no notice.
        if ctx.harness_pid and not pid_exists(ctx.harness_pid):
            return None
        upcoming = CacheGuard.from_ctx(ctx).upcoming_expiry(ctx)
        if upcoming is None:
            return None
        usage, left, lead = upcoming
        if left > lead:
            return left - lead
        minutes = max(1, round(left / 60))
        where = PurePath(ctx.cwd).name if ctx.cwd else ctx.cli_type
        compact = _COMPACT_COMMANDS.get(ctx.cli_type, "/compact")
        notify_desktop(
            f"Prompt cache expires in about {minutes} min",
            format_commands_for_cli(
                f"{where} ({ctx.cli_type}, {token_words(usage.total_input_tokens or 0)} tokens): run {compact}"
                " now to avoid re-sending it all. Stop these: /ar:cache set notify-before off",
                ctx.cli_type,
            ),
        )
        return None


def notify_desktop(title: str, body: str) -> bool:
    """Show a desktop notification; False where there is no way to."""
    # The text travels as arguments, never as script source.
    if sys.platform == "darwin":
        command = ["osascript", "-e", "on run argv", "-e",
                   "display notification (item 2 of argv) with title (item 1 of argv)",
                   "-e", "end run", title, body]
    elif sys.platform.startswith("linux"):
        command = ["notify-send", "--app-name=autorun", "--", title, body]
    else:
        return False
    program = shutil.which(command[0])
    if program is None:
        return False
    try:
        done = subprocess.run([program, *command[1:]], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Desktop notification failed: %s", exc)
        return False
    if done.returncode:
        logger.warning("Desktop notification failed: %s", done.stderr.decode(errors="replace").strip()[:200])
    return done.returncode == 0
