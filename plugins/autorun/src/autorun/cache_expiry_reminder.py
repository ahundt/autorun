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
from collections import OrderedDict
from pathlib import PurePath
from typing import TYPE_CHECKING, Callable

from .cache_guard import CacheGuard, token_words
from .core import resolve_prompt_author
from .logging_utils import get_logger
from .platforms import format_commands_for_cli

if TYPE_CHECKING:
    from .cache_guard import UsageReading
    from .core import EventContext

logger = get_logger(__name__)

_MAX_SESSIONS = 512  # shortcut: least recently used dropped; raise if one daemon serves more
# One conversation at a time per process, so a new one there replaces the last.
_SINGLE_CONVERSATION_CLIS = frozenset({"claude", "pi", "prime"})
_COMPACT_COMMANDS = {"gemini": "/compress", "qwen": "/compress"}


class IdleSessions:
    """Sessions waiting for their user, looked at again on every watchdog tick.

    Nothing is scheduled ahead: a setting changed while a session is idle
    must count from the next tick.

    shortcut: in memory only, so a daemon restart forgets the sessions that
    are idle at that moment; persist if restarts become routine.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: "OrderedDict[str, EventContext]" = OrderedDict()  # session id -> its Stop
        # Sessions a person has typed in. One driven only by other agents or a
        # schedule has nobody to run /compact.
        self._typed_in: "OrderedDict[str, None]" = OrderedDict()
        # session id -> time of the response already notified about
        self._notified: "OrderedDict[str, float | None]" = OrderedDict()

    def observe(self, ctx: EventContext, *, starts_no_turn: bool = False, still_working: bool = False) -> None:
        """Start the wait at Stop; end it when the session does anything else.

        ``starts_no_turn``: a prompt autorun answered without the model.
        ``still_working``: a Stop that was blocked, or has background work.
        """
        if ctx.agent_id:
            return  # a subagent's event says nothing about the conversation
        sid = ctx.session_id
        with self._lock:
            if ctx.event == "UserPromptSubmit" and resolve_prompt_author(ctx) == "user":
                self._keep_newest(self._typed_in, sid, None)
            if starts_no_turn:
                return
            if ctx.event == "Stop" and sid in self._typed_in and not still_working:
                self._keep_newest(self._idle, sid, ctx)
                return
            self._idle.pop(sid, None)
            if ctx.event == "SessionStart" and ctx.cli_type in _SINGLE_CONVERSATION_CLIS and ctx.harness_pid:
                for other, old in list(self._idle.items()):
                    if old.harness_pid == ctx.harness_pid and old.cli_type == ctx.cli_type:
                        del self._idle[other]

    @staticmethod
    def _keep_newest(kept: OrderedDict, key: str, value) -> None:
        kept[key] = value
        kept.move_to_end(key)
        while len(kept) > _MAX_SESSIONS:
            kept.popitem(last=False)

    def notify_due(self, pid_exists: Callable[[int], bool]) -> None:
        """Notify for each idle session whose cache is about to expire, once per response."""
        with self._lock:
            idle = list(self._idle.items())
        for sid, ctx in idle:
            try:
                # A closed session has nothing to compact. A harness whose hooks
                # run under a short-lived process looks closed too: no notice.
                closed = bool(ctx.harness_pid) and not pid_exists(ctx.harness_pid)
                upcoming = None if closed else CacheGuard.from_ctx(ctx).upcoming_expiry(ctx)
            except Exception as exc:
                logger.warning("Cache expiry reminder skipped for %s: %s", sid, exc)
                continue
            with self._lock:
                if self._idle.get(sid) is not ctx:
                    continue  # the session moved on meanwhile
                if closed:
                    del self._idle[sid]
                if upcoming is None or upcoming[0].responded_at == self._notified.get(sid):
                    continue
                self._keep_newest(self._notified, sid, upcoming[0].responded_at)
            _notify(ctx, *upcoming)


def _notify(ctx: EventContext, usage: UsageReading, seconds_left: float) -> None:
    minutes = max(1, round(seconds_left / 60))
    where = PurePath(ctx.cwd or "").name or "session"
    compact = _COMPACT_COMMANDS.get(ctx.cli_type, "/compact")
    notify_desktop(
        f"Prompt cache expires in about {minutes} min",
        format_commands_for_cli(
            f"{where} ({ctx.cli_type}, {token_words(usage.total_input_tokens or 0)} tokens): run {compact}"
            " now to avoid re-sending it all. Stop these: /ar:cache set notify-before off",
            ctx.cli_type,
        ),
    )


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
