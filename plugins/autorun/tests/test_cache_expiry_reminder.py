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
"""A desktop notification comes shortly before an idle session's cache expires.

The cases drive the daemon's own entry points: `_note_idle_session`, which
every hook passes through, and one tick of `watchdog`. Only the notification
program and the clocks are replaced.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from autorun import cache_expiry_reminder as reminder
from autorun import cache_guard, core, session_manager
from autorun import plugins as _plugins  # noqa: F401  (registers command handlers)
from autorun.cache_guard import CacheGuardConfig, cache_command

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cache_expiry"
NOW = 1_794_398_400.0  # the clock the fixtures' timestamps are written against
IDLE_30M_OF_1H = FIXTURES / "claude_1h_lifetime_idle_30m_250k_tokens.jsonl"
FIVE_MINUTE_LIFETIME = FIXTURES / "claude_5m_lifetime_idle_10m_250k_tokens.jsonl"
SMALL_CONTEXT = FIXTURES / "claude_1h_lifetime_idle_2h_20k_tokens.jsonl"
MINUTE = 60


class _Clock:
    now = NOW

    def time(self) -> float:
        return self.now


class Desk:
    """One daemon with one session, and the notifications it showed."""

    def __init__(self, clock, shown):
        self.clock, self.shown = clock, shown
        self.daemon = core.AutorunDaemon(core.app)
        self.id = f"reminder-{uuid.uuid4().hex[:10]}"

    def hook(self, event, session_id=None, response=None, **fields):
        fields.setdefault("cli_type", "claude")
        fields.setdefault("transcript_path", str(IDLE_30M_OF_1H))
        fields.setdefault("harness_pid", os.getpid())
        ctx = core.EventContext(session_id=session_id or self.id, event=event, store=self.daemon.store,
                                cwd="/work/my-project", **fields)
        self.daemon._note_idle_session(ctx, response)

    def command(self, text, cli_type="claude"):
        ctx = core.EventContext(session_id=self.id, event="UserPromptSubmit", prompt=text, cli_type=cli_type,
                                store=self.daemon.store)
        reply = str(core.app.dispatch(ctx))
        self.daemon._note_idle_session(ctx)
        if cli_type == "claude":  # the command was itself a model turn
            self.hook("Stop")
        return reply

    def go_idle(self, **fields):
        self.hook("UserPromptSubmit", prompt="fix the parser", **fields)
        self.hook("Stop", **fields)

    def tick_at(self, minutes_after_now):
        self.clock.now = NOW + minutes_after_now * MINUTE
        self.daemon.running = True

        async def tick_now(awaitable, timeout):
            awaitable.close()
            raise asyncio.TimeoutError

        def stop_after_this_tick():
            self.daemon.running = False

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(core, "disk_reserve_arm", stop_after_this_tick)
            patch.setattr(core.asyncio, "wait_for", tick_now)
            patch.setattr(self.daemon, "active_pids", {os.getpid()})
            asyncio.run(self.daemon.watchdog())
        return len(self.shown)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    state = tmp_path / "sessions"
    state.mkdir()
    monkeypatch.setenv("AUTORUN_TEST_STATE_DIR", str(state))
    session_manager._reset_for_testing()
    clock, shown = _Clock(), []
    monkeypatch.setattr(cache_guard, "time", clock)
    monkeypatch.setattr(reminder, "notify_desktop", lambda title, body: shown.append((title, body)))
    yield Desk(clock, shown)
    session_manager._reset_for_testing()


def test_one_notification_ten_minutes_before_expiry(desk):
    # The fixture's response is 30 minutes old at NOW, so its hour ends at +30.
    desk.go_idle()
    assert desk.tick_at(0) == 0
    assert desk.tick_at(19) == 0
    assert desk.tick_at(21) == 1
    assert desk.tick_at(22) == 1, "one notification per response"
    title, body = desk.shown[0]
    assert title == "Prompt cache expires in about 9 min"
    assert "my-project" in body and "250k tokens" in body and "run /compact now" in body
    assert "/ar:cache set notify-before off" in body


def test_a_machine_asleep_past_expiry_gets_no_late_notification(desk):
    desk.go_idle()
    assert desk.tick_at(0) == 0
    assert desk.tick_at(45) == 0


@pytest.mark.parametrize("event, fields", [
    ("UserPromptSubmit", {"prompt": "next question"}),
    ("PreToolUse", {"tool_name": "Bash"}),
    ("PostCompact", {}),
    ("SessionEnd", {}),
])
def test_activity_ends_the_wait(desk, event, fields):
    desk.go_idle()
    desk.hook(event, **fields)
    assert desk.tick_at(21) == 0


def test_a_command_answered_without_the_model_does_not_end_the_wait(desk):
    desk.go_idle(cli_type="pi")
    desk.hook("UserPromptSubmit", prompt="/ar:status", cli_type="pi")
    assert desk.tick_at(21) == 1


@pytest.mark.parametrize("cli_type, prompt", [
    ("claude", "/ar:go refactor the parser"),
    ("claude", "/ar:status"),
    ("pi", "/ar:go refactor the parser"),
    ("codex", "ar:status"),
    ("opencode", "/ar-status"),
])
def test_a_command_the_model_answers_ends_the_wait(desk, cli_type, prompt):
    desk.go_idle(cli_type=cli_type)
    desk.hook("UserPromptSubmit", prompt=prompt, cli_type=cli_type)
    assert desk.tick_at(21) == 0


@pytest.mark.parametrize("still_working", [
    {"response": {"decision": "block", "reason": "tasks remain"}},
    {"fully_idle": False, "cli_type": "antigravity"},
])
def test_a_stop_that_leaves_the_agent_working_starts_no_wait(desk, still_working):
    desk.hook("UserPromptSubmit", prompt="fix the parser")
    desk.hook("Stop", **still_working)
    assert desk.tick_at(21) == 0


def test_a_second_stop_for_the_same_response_does_not_notify_again(desk):
    desk.go_idle()
    assert desk.tick_at(21) == 1
    desk.go_idle()  # a prompt cancelled before any response
    assert desk.tick_at(22) == 1


@pytest.mark.parametrize("before, change, minute", [
    (None, "set notify-before 25m", 6),
    ("off", "on", 21),
    ("set expired-min-tokens 300k", "set expired-min-tokens 100k", 21),
])
def test_a_setting_changed_while_idle_counts_from_the_next_tick(desk, before, change, minute):
    if before:
        desk.command(f"/ar:cache {before}")
    desk.go_idle(cli_type="claude")
    assert desk.tick_at(1) == 0
    ctx = core.EventContext(session_id=desk.id, event="UserPromptSubmit", prompt=f"/ar:cache {change}",
                            cli_type="claude", store=desk.daemon.store)
    core.app.dispatch(ctx)  # from outside the session, as a global setting would be
    assert desk.tick_at(minute) == 1


def test_a_subagents_event_does_not_end_the_wait(desk):
    desk.go_idle()
    desk.hook("PreToolUse", tool_name="Bash", agent_id="a1")
    assert desk.tick_at(21) == 1


@pytest.mark.parametrize("cli_type, source", [("claude", "clear"), ("claude", "resume"), ("pi", "new")])
def test_switching_conversations_ends_the_wait_of_the_one_left(desk, cli_type, source):
    desk.go_idle(cli_type=cli_type)
    desk.hook("SessionStart", session_id="another", source=source, cli_type=cli_type)
    assert desk.tick_at(21) == 0


def test_a_session_nobody_typed_in_is_left_alone(desk):
    desk.hook("UserPromptSubmit", prompt="review this", prompt_author="automation")
    desk.hook("Stop")
    assert desk.tick_at(21) == 0


def test_a_closed_session_is_left_alone(desk):
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()
    desk.go_idle(harness_pid=process.pid)
    assert desk.tick_at(21) == 0


@pytest.mark.parametrize("transcript", [FIVE_MINUTE_LIFETIME, SMALL_CONTEXT])
def test_short_lifetimes_and_small_contexts_are_left_alone(desk, transcript):
    response_age = {FIVE_MINUTE_LIFETIME: 10, SMALL_CONTEXT: 120}[transcript]
    desk.go_idle(transcript_path=str(transcript))
    for minutes_since_response in (1, 4, 51):
        assert desk.tick_at(minutes_since_response - response_age) == 0


@pytest.mark.parametrize("command", ["set notify-before off", "set notify-before 0", "off", "global off"])
def test_turning_it_off_takes_effect_on_a_session_already_idle(desk, command):
    desk.go_idle()
    assert desk.tick_at(0) == 0
    assert "ar:cache" in desk.command(f"/ar:cache {command}")
    assert desk.tick_at(21) == 0


def test_notify_before_changes_the_lead(desk):
    cache_command("set notify-before 25m", desk.id)
    desk.go_idle()
    assert desk.tick_at(4) == 0
    assert desk.tick_at(6) == 1


def test_a_rejected_lead_changes_nothing(desk):
    assert "cannot parse duration 'soon'" in cache_command("set notify-before soon", desk.id)
    assert CacheGuardConfig.load(desk.id).notify_before_seconds is None


def test_opencode_is_timed_from_the_usage_its_stop_frame_carries(desk):
    usage = {"providerID": "openai", "tokens": {"input": 10_000, "cache": {"read": 240_000, "write": 0}},
             "time": {"completed": (NOW - 30 * MINUTE) * 1000}}
    desk.go_idle(cli_type="opencode", transcript_path=None, last_response_usage=usage)
    assert desk.tick_at(19) == 0
    assert desk.tick_at(21) == 1
    assert "/ar-cache set notify-before off" in desk.shown[0][1]


@pytest.mark.parametrize("platform, program", [("darwin", "osascript"), ("linux", "notify-send"), ("win32", None)])
def test_text_reaches_the_notification_program_as_arguments(monkeypatch, platform, program):
    calls = []
    monkeypatch.setattr(reminder.sys, "platform", platform)
    monkeypatch.setattr(reminder.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(reminder.subprocess, "run",
                        lambda command, **_: calls.append(command) or subprocess.CompletedProcess(command, 0, b"", b""))
    body = 'a "quoted" $(name)'
    assert reminder.notify_desktop("Title", body) is (program is not None)
    if program:
        assert calls[0][0] == f"/bin/{program}" and calls[0][-2:] == ["Title", body]
    else:
        assert calls == []


def test_no_notification_program_is_not_an_error(monkeypatch):
    monkeypatch.setattr(reminder.sys, "platform", "linux")
    monkeypatch.setattr(reminder.shutil, "which", lambda name: None)
    assert reminder.notify_desktop("Title", "body") is False
