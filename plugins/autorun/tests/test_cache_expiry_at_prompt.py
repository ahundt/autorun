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
"""The cache guard checks a prompt before it re-sends an expired cache.

A prompt sent after the last response's cache lifetime has passed re-writes
the whole context at the cache-write price. The check that catches it,
``expired``, trips when the time since the last response exceeds the
lifetime that response wrote (3,600 s for ``ephemeral_1h_input_tokens``, 300 s
for ``ephemeral_5m_input_tokens``) and the context (input + cache read +
cache write) is at or above ``expired_min_tokens`` (default 200,000). At
prompt time it is the only check that runs; ``ratio``, ``read`` and ``age``
stay at tool time. ``/ar:cache on`` blocks, ``/ar:cache warn`` only tells,
``/ar:cache off`` stops both, and resending the same text passes.

Every case dispatches through ``app.dispatch`` with the fixture transcripts
in ``tests/fixtures/cache_expiry/``, whose timestamps are fixed against the
clock below. The clock replaces ``autorun.cache_guard.time``, the same seam
``tests/test_cache_guard.py`` drives, so the state locks underneath keep real
time.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from autorun import plugins as _plugins  # noqa: F401  (registers command handlers and chains)
from autorun.config import CONFIG
from autorun.core import EventContext, ThreadSafeDB, app
from autorun.platforms import PLATFORMS, hook_platforms

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cache_expiry"
NOW = 1_794_398_400.0  # 2026-11-11T12:00:00Z; every fixture timestamp is relative to it

EXPIRED_1H = FIXTURES / "claude_1h_lifetime_idle_2h_250k_tokens.jsonl"
FRESH_1H = FIXTURES / "claude_1h_lifetime_idle_30m_250k_tokens.jsonl"
EXPIRED_5M = FIXTURES / "claude_5m_lifetime_idle_10m_250k_tokens.jsonl"
SMALL_EXPIRED_1H = FIXTURES / "claude_1h_lifetime_idle_2h_20k_tokens.jsonl"
PI_NO_LIFETIME = FIXTURES / "pi_no_lifetime_idle_2h_250k_tokens.jsonl"
ANTIGRAVITY_NO_LIFETIME = FIXTURES / "antigravity_no_lifetime_idle_2h_250k_tokens.jsonl"
CODEX_ROLLOUT = FIXTURES / "codex_rollout_idle_2h_250k_tokens.jsonl"
NO_USAGE = FIXTURES / "claude_no_usage_record.jsonl"
# Built at test time: a repository test forbids tracked binary files.
UNREADABLE_BYTES = (
    b"\xff\xfe\x00\x00\x89PNG\r\n\x1a\n" + bytes(range(256)) + b"\n" + b'{"type": "assistant", "message": {"usage": \n'
)

EXPIRED_NOTICE = "cache expired"  # section 5.4.2 item 4: "this session's prompt cache expired ..."
RESEND_LINE = "Send again to proceed"
TOOL_TIME_HINTS = ("Tripped axes", "/ar:cache ok 3", "/ar:cache set ratio", "/ar:cache set read", "/ar:cache set age")


class _FrozenClock:
    def __init__(self, now: float):
        self.now = now

    def time(self) -> float:
        return self.now


@pytest.fixture
def clock(tmp_path, monkeypatch):
    """Per-test session state and a cache-guard clock the test advances."""
    from autorun import cache_guard, session_manager

    state = tmp_path / "sessions"
    state.mkdir()
    monkeypatch.setenv("AUTORUN_TEST_STATE_DIR", str(state))
    session_manager._reset_for_testing()
    frozen = _FrozenClock(NOW)
    monkeypatch.setattr(cache_guard, "time", frozen)
    yield frozen
    session_manager._reset_for_testing()


class Session:
    def __init__(self, cli_type: str = "claude", transcript: Path | None = None, store: ThreadSafeDB | None = None):
        self.id = f"k2-{cli_type}-{uuid.uuid4().hex[:10]}"
        self.cli_type = cli_type
        self.transcript = str(transcript) if transcript else None
        self.store = store or ThreadSafeDB()  # sessions sharing one store share the daemon's cache

    def prompt(self, text: str, **fields) -> dict:
        fields.setdefault("harness_entrypoint", "cli" if self.cli_type == "claude" else None)
        return app.dispatch(
            EventContext(
                session_id=self.id,
                event="UserPromptSubmit",
                prompt=text,
                cli_type=self.cli_type,
                transcript_path=self.transcript,
                store=self.store,
                **fields,
            )
        )

    def compact(self, instructions: str | None = None, trigger: str = "manual", **fields) -> dict:
        """Claude Code's PreCompact hook: `/compact [instructions]`, or an automatic one."""
        fields.setdefault("harness_entrypoint", "cli" if self.cli_type == "claude" else None)
        return app.dispatch(
            EventContext(
                session_id=self.id,
                event="PreCompact",
                prompt=instructions or "",
                source=trigger,
                cli_type=self.cli_type,
                transcript_path=self.transcript,
                store=self.store,
                **fields,
            )
        )

    def command(self, text: str) -> dict:
        """A command the user types; it must never be blocked itself."""
        response = self.prompt(text)
        assert not blocked(response), f"the user's command {text!r} was blocked: {response}"
        return response

    def tool(self, command: str = "git status") -> dict:
        return app.dispatch(
            EventContext(
                session_id=self.id,
                event="PreToolUse",
                tool_name=PLATFORMS[self.cli_type].tool_names["bash"],
                tool_input={"command": command},
                cli_type=self.cli_type,
                transcript_path=self.transcript,
                store=self.store,
            )
        )


def blocked(response: dict | None) -> bool:
    response = response or {}
    hook_output = response.get("hookSpecificOutput") or {}
    return (
        response.get("decision") in {"block", "deny"}
        or hook_output.get("permissionDecision") == "deny"
        or response.get("continue") is False
        or response.get("terminationBehavior") == "terminate"
    )


def model_text(response: dict | None) -> str:
    """What the model reads of an allowed prompt's response, on any harness."""
    response = response or {}
    texts = [(response.get("hookSpecificOutput") or {}).get("additionalContext") or ""]
    for step in response.get("injectSteps") or []:
        inner = step.get("systemMessage")
        texts.append(step.get("ephemeralMessage") or (inner or {}).get("systemMessage") or "")
    return "\n".join(filter(None, texts))


def text_of(response: dict | None) -> str:
    return json.dumps(response or {}, ensure_ascii=False)


def armed(transcript: Path, cli_type: str = "claude", mode: str = "on") -> Session:
    session = Session(cli_type, transcript)
    session.command(f"ar:cache {mode}")
    return session


# ─── which transcripts block ──────────────────────────────────────────────


def test_prompt_time_blocks_exactly_the_expired_large_contexts(clock, tmp_path):
    runs = {
        "claude 1h lifetime, idle 2h, 250k": ("claude", EXPIRED_1H),
        "claude 1h lifetime, idle 30m, 250k": ("claude", FRESH_1H),
        "claude 5m lifetime, idle 10m, 250k": ("claude", EXPIRED_5M),
        "claude 1h lifetime, idle 2h, 20k": ("claude", SMALL_EXPIRED_1H),
        "pi, no lifetime, no age set": ("pi", PI_NO_LIFETIME),
        "codex rollout, idle 2h, 250k": ("codex", CODEX_ROLLOUT),
        "claude, no usage record": ("claude", NO_USAGE),
        "claude, unreadable bytes": ("claude", tmp_path / "unreadable_transcript.jsonl"),
    }
    runs["claude, unreadable bytes"][1].write_bytes(UNREADABLE_BYTES)
    if sys.platform != "win32" and os.geteuid() != 0:
        locked = tmp_path / "locked.jsonl"
        shutil.copy2(EXPIRED_1H, locked)
        locked.chmod(0)
        runs["claude, file that cannot be opened"] = ("claude", locked)
    for platform_name in sorted(set(PLATFORMS) - {"claude", "codex", "pi"}):
        runs[f"{platform_name}, no transcript"] = (platform_name, None)

    outcomes = {}
    for label, (cli_type, transcript) in runs.items():
        response = armed(transcript, cli_type).prompt("Continue with the refactor.")
        outcomes[label] = "block" if blocked(response) else "pass"

    expected = {label: "pass" for label in runs}
    expected["claude 1h lifetime, idle 2h, 250k"] = "block"
    expected["claude 5m lifetime, idle 10m, 250k"] = "block"
    expected["codex rollout, idle 2h, 250k"] = "block"  # an assumed 1 h, idle twice that
    assert outcomes == expected


def test_next_prompt_reads_new_usage_inside_the_memo_window(clock, tmp_path):
    transcript = tmp_path / "same-session.jsonl"
    shutil.copyfile(EXPIRED_1H, transcript)
    session = Session("claude", transcript)
    assert outcome(session.prompt("First prompt.")) == "hold"
    with transcript.open("a") as stream:
        stream.write(FRESH_1H.read_text())
    # The clock has not advanced; the old reading is still within the memo TTL.
    assert outcome(session.prompt("Different prompt after a response.")) == "silent"


@pytest.mark.parametrize(("read", "written", "expected"), [(0, 0, "silent"), (1, 0, "hold"), (0, 1, "hold")])
def test_expiry_requires_cached_tokens(clock, tmp_path, read, written, expected):
    transcript = tmp_path / "usage.jsonl"
    transcript.write_text(json.dumps({
        "type": "assistant", "timestamp": clock.now - 2,
        "message": {"usage": {"input_tokens": 250_000, "cache_read_input_tokens": read,
                              "cache_creation_input_tokens": written}},
    }) + "\n")
    session = Session("claude", transcript)
    session.command("ar:cache set age 1s")
    assert outcome(session.prompt("Continue.")) == expected


def test_a_recorded_lifetime_counts_as_a_cache_without_the_aggregate_fields(clock, tmp_path):
    """A row can report its cache write only in the nested per-lifetime counts."""
    transcript = tmp_path / "usage.jsonl"
    transcript.write_text(json.dumps({
        "type": "assistant", "timestamp": clock.now - 600,
        "message": {"usage": {"input_tokens": 240_000,
                              "cache_creation": {"ephemeral_5m_input_tokens": 100}}},
    }) + "\n")
    assert outcome(Session("claude", transcript).prompt("Continue.")) != "silent"


def test_a_transcript_that_stops_reading_keeps_the_notice_from_the_last_reading(clock, tmp_path):
    transcript = tmp_path / "usage.jsonl"
    shutil.copyfile(EXPIRED_1H, transcript)
    session = armed(transcript, mode="warn")
    assert outcome(session.prompt("Continue with the refactor.")) == "notice"
    transcript.rename(tmp_path / "moved.jsonl")
    assert outcome(session.prompt("Continue with the refactor.")) == "notice"


def test_reading_the_same_response_again_does_not_renew_the_remembered_reading(clock, tmp_path):
    """The remembered reading may be reused for a short time after it was
    taken. A second prompt check of the same response must not restart that
    time, or a frame that cannot be read is answered from a response that a
    newer one has replaced."""
    from autorun import cache_guard

    transcript = tmp_path / "usage.jsonl"
    shutil.copyfile(EXPIRED_1H, transcript)
    session = armed(transcript, mode="warn")
    assert outcome(session.prompt("Continue with the refactor.")) == "notice"
    clock.now += cache_guard._MEMO_TTL_SECONDS / 2
    assert outcome(session.prompt("Continue with the refactor.")) == "notice"
    clock.now += cache_guard._MEMO_TTL_SECONDS * 0.6  # past the first reading's time, not the second's
    transcript.rename(tmp_path / "moved.jsonl")
    assert outcome(session.prompt("Continue with the refactor.")) == "silent"


def test_cache_ok_lets_the_next_prompt_through_once(clock):
    session = armed(EXPIRED_1H)
    session.command("ar:cache ok")  # nothing held: the ok waits for the next prompt
    assert not blocked(session.prompt("Now update the changelog.")), "/ar:cache ok did not pass the next prompt"
    assert blocked(session.prompt("Then run the tests.")), "one /ar:cache ok passed more than one prompt"


def test_the_first_line_of_a_hold_says_what_why_the_cost_and_both_ways_out(clock):
    """Claude Code prints the reason after "blocked by hook:", and readers stop
    at the first line, so every fact a newcomer needs must be on it."""
    session = armed(EXPIRED_1H)
    held = session.prompt("Continue with the refactor.")
    first = (held.get("reason") or held.get("systemMessage") or "").splitlines()[0]
    for fact in ("cost saver held this prompt", "-token context", "1 h cache expired",
                 "threshold 200k", "Send again to proceed", "/clear",
                 f"claude --resume {session.id}"):
        assert fact in first, f"{fact!r} is not on the first line: {first!r}"


@pytest.mark.parametrize("cli_type", ["claude", "codex"])
@pytest.mark.parametrize("marked", [
    '[T3 Code: the agent in T3 thread "a8afe6b6" sent this message, not the user.]\n\nRun the tests.',
    "[T3 Code: scheduled task nightly-report]\n\nSummarize the day.",
])
def test_t3_code_agent_and_scheduled_prompts_are_never_held(clock, cli_type, marked):
    """T3 Code marks prompts no person typed; holding one would stall an unattended task."""
    session = armed(EXPIRED_1H, cli_type)
    assert outcome(session.prompt(marked, harness_entrypoint="t3-code")) == "silent"


def test_assumed_lifetime_holds_only_past_the_factor():
    from autorun.cache_guard import UsageReading, _assumed_lifetime_long_past

    def reading(age_hours: float, assumed: float | None = 3600.0) -> UsageReading:
        return UsageReading(total_input_tokens=200_000, cache_read_tokens=200_000,
                            cache_age_seconds=age_hours * 3600, assumed_lifetime_seconds=assumed)

    assert not _assumed_lifetime_long_past(reading(1.5))
    assert _assumed_lifetime_long_past(reading(2.0))
    assert not _assumed_lifetime_long_past(reading(9.0, assumed=None)), "CONFIG's generic guess must never hold"


def test_resending_the_blocked_text_passes_and_other_text_still_blocks(clock):
    session = armed(EXPIRED_1H)
    first = session.prompt("Continue with the refactor.")
    assert blocked(first), f"an expired 250k-token cache did not block: {first}"
    again = session.prompt("Continue with the refactor.")
    assert not blocked(again), f"resending the same text was blocked again: {again}"
    twin = session.prompt("Continue with the refactor.")  # a second hook for the same prompt sees the same pass
    assert not blocked(twin), f"two hooks for one resent prompt disagreed: {twin}"
    other = session.prompt("Now update the changelog.")
    assert blocked(other), f"the resend pass became a pass for every prompt: {other}"
    next_expiry(session, clock)
    later = session.prompt("Continue with the refactor.")
    assert blocked(later), f"the resend pass outlived its expiry: {later}"


def test_a_hold_recorded_by_1_0_0rc4_still_passes_its_resend_after_the_upgrade(clock):
    """1.0.0rc4 stored the bare prompt digest. A prompt held just before the
    upgrade must not be held a second time when it is resent after it.

    1.0.0rc4 never removed a digest once its resend passed, so the record can
    also name text it held days earlier, such as "continue". That text passes
    once too, but it says what the send costs instead of passing silently."""
    import hashlib

    from autorun import cache_guard

    session = armed(EXPIRED_1H)
    digest = hashlib.sha256(b"Continue with the refactor.").hexdigest()
    EventContext(session_id=session.id, event="UserPromptSubmit", store=session.store).state_set(
        cache_guard._RESENT_PROMPTS_KEY, [digest])
    assert outcome(session.prompt("Continue with the refactor.")) == "notice"
    assert not blocked(session.prompt("Continue with the refactor."))  # second hook, same prompt
    next_expiry(session, clock)
    assert blocked(session.prompt("Continue with the refactor.")), "the 1.0.0rc4 record outlived its expiry"


def _compacted(transcript: Path, source: Path, clock: _FrozenClock) -> Path:
    """`source` followed by the two rows Claude Code writes for a manual
    `/compact`: a `system` `compact_boundary` row and the summary as a `user`
    row. Neither carries usage, so the newest usage row is the one before."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(clock.now - 30))
    rows = [
        {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted",
         "isMeta": False, "timestamp": stamp, "uuid": "c-0001",
         "compactMetadata": {"trigger": "manual", "preTokens": 250_000, "postTokens": 12_910}},
        {"type": "user", "isCompactSummary": True, "timestamp": stamp, "uuid": "c-0002",
         "message": {"role": "user", "content": "This session is being continued from a previous conversation."}},
    ]
    transcript.write_text(source.read_text() + "".join(json.dumps(row) + "\n" for row in rows))
    return transcript


def test_a_prompt_after_a_manual_compact_is_not_held_for_the_context_it_replaced(clock, tmp_path):
    """`/compact` already re-sent the old context to summarise it, and the next
    prompt sends only the summary. The response before the compaction is no
    measure of what this prompt costs."""
    transcript = _compacted(tmp_path / "compacted.jsonl", EXPIRED_1H, clock)
    assert outcome(Session("claude", transcript).prompt("Continue with the refactor.")) == "silent"
    assert outcome(armed(transcript, mode="warn").prompt("Continue with the refactor.")) == "silent"


def test_a_response_written_after_a_compaction_is_read_as_usual(clock, tmp_path):
    """Auto-compaction runs inside a turn, so responses follow the boundary;
    the newest of them decides, as it does without a compaction."""
    transcript = _compacted(tmp_path / "compacted.jsonl", FRESH_1H, clock)
    with transcript.open("a") as stream:
        stream.write(EXPIRED_1H.read_text())
    assert outcome(Session("claude", transcript).prompt("Continue with the refactor.")) == "hold"


@pytest.mark.parametrize(
    ("configured", "expected"),
    [("block", "hold"), ("warn", "notice"), ("off", "silent"), ("Off", "silent"), (None, "silent"),
     ("hold-please", "hold")],
)
def test_the_config_file_action_is_block_warn_or_off(clock, monkeypatch, configured, expected):
    """`off` in autorun.config.json is the same word as `/ar:cache off`; an
    unknown word keeps the built-in default instead of a setting nobody wrote."""
    monkeypatch.setitem(CONFIG, "cache_guard_expired_prompt_action", configured)
    assert outcome(Session("claude", EXPIRED_1H).prompt("Continue with the refactor.")) == expected


# Every case below drives the one fake clock (`clock`), so a one-hour or ten-day
# duration is a number assigned to `clock.now`, never a wait.
SCOPES = {"session": ("", ""), "global": ("global ", "--global ")}  # (`/ar:cache` word, `/ar:ok` flag)


def next_expiry(session: Session, clock: _FrozenClock) -> None:
    """Move to a later expired cache: another response was written, so this is another expiry."""
    other = EXPIRED_5M if session.transcript == str(EXPIRED_1H) else EXPIRED_1H
    session.transcript = str(other)
    clock.now += 10  # past the few seconds the usage reading is memoised for on this clock


def outcome(response: dict) -> str:
    """What the prompt check did: hold the prompt, tell and send it, or stay silent."""
    if blocked(response):
        return "hold"
    return "notice" if EXPIRED_NOTICE in text_of(response) else "silent"


def observer(scope: str, setter: Session) -> Session:
    """The session whose prompts are checked: the setter, or another one for a global setting."""
    return setter if scope == "session" else Session("claude", EXPIRED_1H)


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize(
    ("command", "during"), [("on", "hold"), ("warn", "notice"), ("off", "silent")], ids=["on", "warn", "off"]
)
@pytest.mark.parametrize(
    ("duration", "after_an_hour", "after_ten_days"),
    [("", None, None), ("1h", "hold", "hold"), ("perm", None, None)],
    ids=["standing", "1h", "perm"],
)
def test_on_warn_off_apply_to_a_session_or_to_every_session_and_timed_ones_lapse(
    clock, scope, command, during, duration, after_an_hour, after_ten_days
):
    """`on|warn|off [5m|1h|perm]`, with or without `global`, as for the other switches.

    A timed setting returns to what was there before (here the default, hold);
    a standing or `perm` one stays.
    """
    setter = Session("claude", EXPIRED_1H)
    setter.command(f"ar:cache {SCOPES[scope][0]}{command} {duration}".strip())
    watched = observer(scope, setter)
    # Each prompt has its own text: resending a held prompt's text is its one-time pass.
    assert outcome(watched.prompt("Now.")) == during
    clock.now = NOW + 3601
    assert outcome(watched.prompt("After an hour.")) == (after_an_hour or during)
    clock.now = NOW + 10 * 86400
    assert outcome(watched.prompt("After ten days.")) == (after_ten_days or during)


def test_a_session_setting_overrides_the_global_one(clock):
    setter = Session("claude", EXPIRED_1H)
    setter.command("ar:cache global off")
    other = Session("claude", EXPIRED_1H)
    assert outcome(other.prompt("Continue.")) == "silent"
    other.command("ar:cache on")
    assert outcome(other.prompt("Continue.")) == "hold"
    assert outcome(setter.prompt("Continue.")) == "silent", "the session setting leaked into another session"


def test_on_warn_off_take_a_duration_or_perm_and_refuse_a_count(clock):
    """A count means uses; a mode switch has none. `ok` is the setting that counts."""
    session = Session("claude", EXPIRED_1H)
    for command in ("on", "warn", "off"):
        reply = session.command(f"ar:cache {command} 3")
        assert "not a count" in text_of(reply), f"{command} accepted a count: {reply}"
    assert outcome(session.prompt("Continue.")) == "hold", "a refused count still changed the setting"


# `/ar:ok cache [words]` and `/ar:cache ok [words]` are one grant, spelled six ways.
OK_SPELLINGS = [
    ("session", "ar:ok cache {w}"),
    ("session", "ar ok cache {w}"),
    ("session", "ar:ok {w} cache"),
    ("session", "ar:cache ok {w}"),
    ("global", "ar:ok --global cache {w}"),
    ("global", "ar ok --global cache {w}"),
    ("global", "ar:cache global ok {w}"),
    ("global", "ar:cache --global ok {w}"),
]


def run_prompts(session: Session, how_many: int, start: int = 0) -> list[str]:
    return [outcome(session.prompt(f"Prompt {start + i}.")) for i in range(how_many)]


@pytest.mark.parametrize(("scope", "spelling"), OK_SPELLINGS, ids=[f"{s}:{t}" for s, t in OK_SPELLINGS])
@pytest.mark.parametrize(
    ("words", "plan"),
    [
        ("", [("pass", 1), ("hold", 1)]),
        ("1", [("pass", 1), ("hold", 1)]),
        ("2", [("pass", 2), ("hold", 1)]),
        ("5m", [("pass", 3), ("at", 299), ("pass", 1), ("at", 302), ("hold", 1)]),
        ("2 5m", [("pass", 2), ("hold", 1)]),
        ("perm", [("pass", 3), ("at", 10 * 86400), ("pass", 1)]),
    ],
    ids=["default", "1", "2", "5m", "2+5m", "perm"],
)
def test_ok_for_the_cache_follows_the_count_and_time_rules_of_ar_ok(clock, scope, spelling, words, plan):
    """Count, duration, both, and `perm`, in every spelling, per session and global."""
    if scope == "session" and "{w} cache" in spelling and not words:
        pytest.skip("the scope-before-pattern spelling needs a scope word")
    setter = Session("claude", EXPIRED_1H)
    setter.command(spelling.format(w=words).replace("  ", " ").strip())
    watched = observer(scope, setter)
    seen = 0
    for step, amount in plan:
        if step == "at":
            clock.now = NOW + amount
            continue
        got = run_prompts(watched, amount, start=seen)
        seen += amount
        assert got == [step if step == "hold" else "silent"] * amount, f"{words!r} via {spelling!r}: {step} x{amount} gave {got}"


@pytest.mark.parametrize("words", ["0", "-1", "forever", "5x"])
def test_ok_for_the_cache_rejects_a_bad_count_or_duration_and_grants_nothing(clock, words):
    session = Session("claude", EXPIRED_1H)
    reply = session.command(f"ar:ok cache {words}")
    assert "granted" not in text_of(reply), f"{words!r} was accepted: {reply}"
    assert outcome(session.prompt("Continue.")) == "hold", f"{words!r} granted a pass anyway"


def test_a_quoted_cache_is_an_ordinary_allow_pattern_and_global_is_accepted(clock):
    session = armed(EXPIRED_1H)
    reply = session.command("ar:ok 'cache'")
    assert "Allowed" in text_of(reply) and "override granted" not in text_of(reply), reply
    assert blocked(session.prompt("Continue with the refactor.")), "a quoted 'cache' passed the cache hold"

    from autorun.cache_guard import cache_command

    assert "override granted" in cache_command("--global ok", f"k5-{uuid.uuid4().hex[:8]}")


def test_a_resend_and_an_ok_for_the_same_hold_spend_both_passes(clock):
    session = armed(EXPIRED_1H)
    assert outcome(session.prompt("continue")) == "hold"
    session.command("ar:cache ok")
    assert outcome(session.prompt("continue")) == "silent"  # resent: passes, and spends the ok too
    assert outcome(session.prompt("totally different")) == "hold", "an unspent ok passed the next expired cache"


def test_a_hold_that_was_answered_with_other_text_does_not_pass_its_text_later(clock):
    session = armed(EXPIRED_1H)
    assert outcome(session.prompt("continue")) == "hold"
    session.command("ar:cache ok 1")  # sends "continue" and keeps one pass
    assert outcome(session.prompt("something else")) == "silent"  # the pass is spent here
    next_expiry(session, clock)
    assert outcome(session.prompt("continue")) == "hold", "the old hold's text passed unheld"


def test_a_later_expiry_holds_the_same_text_again_even_without_a_prompt_between(clock):
    session = armed(EXPIRED_1H)
    assert outcome(session.prompt("continue")) == "hold"
    assert outcome(session.prompt("continue")) == "silent"  # resent: passes this expiry
    next_expiry(session, clock)  # a response, then the cache expires again with no prompt in between
    assert outcome(session.prompt("continue")) == "hold", "a hold from an earlier expiry passed"


@pytest.mark.parametrize(
    ("setter", "during"),
    [("ar:cache global off", "silent"), ("ar:cache --global off", "silent"), ("ar:ok --global cache", "silent"),
     ("ar:cache global warn", "notice"), ("ar:cache --global warn", "notice")],
)
def test_a_global_setting_reaches_a_session_the_daemon_already_cached(clock, setter, during):
    """Sessions sharing one store, as in the daemon: a stale cached read must not hide the change."""
    shared = ThreadSafeDB()
    first, second = Session("claude", EXPIRED_1H, shared), Session("claude", EXPIRED_1H, shared)
    assert outcome(first.prompt("warm one")) == "hold" and outcome(second.prompt("warm two")) == "hold"
    first.command(setter)
    assert outcome(second.prompt("after the change")) == during, f"{setter!r} did not reach the other session"


@pytest.mark.parametrize("spelling", ["ar:ok cache", "ar ok cache", "ar:cache ok"])
def test_every_ok_spelling_passes_one_prompt_and_the_next_is_held(clock, spelling):
    assert blocked(armed(EXPIRED_1H).prompt("Continue with the refactor.")), "control: the expired cache did not block"
    session = armed(EXPIRED_1H)
    session.command(spelling)
    assert not blocked(session.prompt("Now update the changelog.")), f"{spelling!r} did not pass the next prompt"
    assert blocked(session.prompt("Then run the tests.")), f"{spelling!r} passed more than one prompt"


# ─── /ar:cache ok sends the held prompt ───────────────────────────────────


def _forwarded(response: dict) -> str | None:
    """The held prompt an `ok` reply gives the AI, or None."""
    context = (response.get("hookSpecificOutput") or {}).get("additionalContext") or ""
    if "<held-prompt>" not in context:
        return None
    return context.split("<held-prompt>\n", 1)[1].rsplit("\n</held-prompt>", 1)[0]


@pytest.mark.parametrize("spelling", ["ar:ok cache", "ar ok cache", "ar:cache ok"])
def test_ok_after_a_hold_sends_the_held_prompt_in_its_own_request(clock, spelling):
    """On Claude Code a typed command is a model request. The `ok` request
    carries the held prompt as the user's message, so one request answers it,
    and no pass is left over for a later expiry."""
    session = armed(EXPIRED_1H)
    assert outcome(session.prompt("Continue with the refactor.")) == "hold"
    reply = session.command(spelling)
    assert _forwarded(reply) == "Continue with the refactor.", reply
    assert "sending the held prompt" in reply.get("systemMessage", ""), reply
    assert "held-prompt" not in reply.get("systemMessage", ""), "the user was shown the AI's copy"
    assert outcome(session.prompt("Now update the changelog.")) == "hold", "the forwarding ok left a pass behind"
    assert _forwarded(session.command(spelling)) == "Now update the changelog."
    assert _forwarded(session.command(spelling)) is None, "one held prompt was sent twice"


def test_a_resent_prompt_is_not_sent_again_by_a_later_ok(clock):
    session = armed(EXPIRED_1H)
    assert outcome(session.prompt("continue")) == "hold"
    assert outcome(session.prompt("continue")) == "silent"
    assert _forwarded(session.command("ar:cache OK")) is None, "a prompt already resent was sent twice"


def test_ok_with_a_count_sends_the_held_prompt_and_keeps_the_passes_it_names(clock):
    session = armed(EXPIRED_1H)
    assert outcome(session.prompt("continue")) == "hold"
    assert _forwarded(session.command("ar:cache ok 2")) == "continue"
    assert [outcome(session.prompt(f"prompt {n}")) for n in range(3)] == ["silent", "silent", "hold"]


def test_a_hold_from_an_earlier_expiry_or_a_long_prompt_is_not_sent(clock):
    session = armed(EXPIRED_1H)
    assert outcome(session.prompt("continue")) == "hold"
    next_expiry(session, clock)
    assert _forwarded(session.command("ar:cache ok")) is None, "a prompt held in another expiry was sent"
    long_text = "x" * 9_001
    session = armed(EXPIRED_1H)
    assert outcome(session.prompt(long_text)) == "hold"
    reply = session.command("ar:cache ok")
    assert _forwarded(reply) is None and "override granted" in text_of(reply), reply
    assert outcome(session.prompt(long_text)) == "silent"


# ─── a manual /compact on an expired cache ────────────────────────────────


def test_a_manual_compact_on_an_expired_cache_is_held_until_it_is_run_again(clock):
    """Summarising sends the whole old context once more, so `/compact` costs
    what the prompt after it would have. The same `/compact` again passes."""
    session = Session("claude", EXPIRED_1H)
    held = session.compact()
    assert set(held) == {"decision", "reason"} and held["decision"] == "block", held
    assert "held /compact" in held["reason"] and "Run /compact again" in held["reason"]
    assert "/ar:cache ok" not in held["reason"], "the hold offered a command that costs a full request"
    assert not session.compact(), "the same /compact was held twice"
    assert blocked(session.compact("keep the test results")), "other instructions passed on the first's hold"
    assert not session.compact("keep the test results")


@pytest.mark.parametrize(
    ("transcript", "trigger", "mode", "entrypoint"),
    [(EXPIRED_1H, "auto", None, "cli"), (FRESH_1H, "manual", None, "cli"),
     (SMALL_EXPIRED_1H, "manual", None, "cli"), (EXPIRED_1H, "manual", "warn", "cli"),
     (EXPIRED_1H, "manual", "off", "cli"), (EXPIRED_1H, "manual", None, "sdk-py")],
    ids=["automatic", "fresh", "small", "warn", "off", "sdk-entrypoint"],
)
def test_a_compact_that_is_not_held_writes_nothing(clock, transcript, trigger, mode, entrypoint):
    """An automatic compaction is never held: blocking it leaves the context
    over its limit. Nothing is written for a pass, because a PreCompact hook's
    output becomes instructions for the summary."""
    session = Session("claude", transcript) if mode is None else armed(transcript, mode=mode)
    assert session.compact(trigger=trigger, harness_entrypoint=entrypoint) in (None, {})


def test_a_compact_hold_and_a_prompt_hold_are_separate(clock):
    session = Session("claude", EXPIRED_1H)
    assert blocked(session.compact())
    assert blocked(session.prompt("Continue with the refactor.")), "a /compact hold passed a prompt"
    assert not session.compact()
    assert not blocked(session.prompt("Continue with the refactor."))


@pytest.mark.parametrize("cli_type", ["codex", "gemini"])
def test_compact_is_held_only_where_the_platform_declares_it(clock, cli_type):
    assert "PreCompact" not in PLATFORMS[cli_type].hook_protocol.context_events_with_block_decision
    session = Session(cli_type, EXPIRED_1H)
    assert session.compact(harness_entrypoint="cli") in (None, {})


def test_the_precompact_payload_and_block_reach_claude_code_in_its_own_fields():
    from autorun.core import normalize_hook_payload, validate_hook_response

    normalized = normalize_hook_payload({
        "hook_event_name": "PreCompact", "session_id": "s", "trigger": "manual",
        "custom_instructions": "keep the test results", "transcript_path": "/nonexistent",
    })
    assert (normalized["source"], normalized["prompt"]) == ("manual", "keep the test results")
    auto = normalize_hook_payload({"hook_event_name": "PreCompact", "session_id": "s", "trigger": "auto",
                                   "custom_instructions": None})
    assert (auto["source"], auto["prompt"]) == ("auto", "")
    response = validate_hook_response(
        "PreCompact", {"decision": "block", "reason": "r", "continue": True, "systemMessage": "r"}, cli_type="claude")
    assert response == {"decision": "block", "reason": "r"}


def test_a_prompt_the_user_did_not_type_is_never_blocked(clock):
    control = armed(EXPIRED_1H).prompt("Continue with the refactor.")
    assert blocked(control), f"control: the user's own prompt was not blocked: {control}"

    cases = {
        "subagent": ({"agent_id": "subagent-1"}, "Continue with the refactor."),
        "task notification": ({}, "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>"),
        "agent message": ({}, '<agent-message from="worker">Finished the review.</agent-message>'),
        "cross-session message": ({}, '<cross-session-message from="other">Rebased.</cross-session-message>'),
        "model": ({"prompt_author": "model"}, "Continue with the refactor."),
        "automation": ({"prompt_author": "automation"}, "Continue with the refactor."),
    }
    passed_through = {}
    for label, (fields, text) in cases.items():
        passed_through[label] = not blocked(armed(EXPIRED_1H).prompt(text, **fields))
    assert passed_through == {label: True for label in cases}


def test_user_thresholds_stay_at_tool_time(clock):
    """``ratio``, ``read`` and ``age`` set by the user never block a prompt."""
    thresholds = ("ar:cache set age 10m", "ar:cache set ratio 0.999", "ar:cache set read 300k")

    control = armed(EXPIRED_1H)
    for command in thresholds:
        control.command(command)
    blocked_by_expiry = control.prompt("Continue with the refactor.")
    assert blocked(blocked_by_expiry), f"control: the expired cache did not block: {blocked_by_expiry}"
    assert "Tripped axes" not in text_of(blocked_by_expiry), "the prompt block reports tool-time axes"

    session = armed(FRESH_1H)
    for command in thresholds:
        session.command(command)
    at_prompt = session.prompt("Continue with the refactor.")
    assert not blocked(at_prompt), f"a user threshold blocked a prompt on an unexpired cache: {at_prompt}"
    at_tool = session.tool()
    assert blocked(at_tool), f"the same thresholds stopped working at tool time: {at_tool}"


# ─── a prompt denial blocks only on a harness that declares it ────────────


@pytest.mark.parametrize("cli_type", sorted(p.name for p in hook_platforms()))
def test_a_prompt_denial_blocks_exactly_where_the_platform_declares_it(clock, cli_type):
    protocol = PLATFORMS[cli_type].hook_protocol
    reason = "k4 denial reason"
    response = EventContext(session_id=f"k4-{cli_type}", event="UserPromptSubmit", prompt="hi", cli_type=cli_type).deny(reason)
    assert blocked(response) == ("UserPromptSubmit" in protocol.context_events_with_block_decision), response
    assert reason in text_of(response), f"the denial text was dropped on {cli_type}: {response}"
    if blocked(response) and cli_type != "antigravity":
        assert response.get("reason") == reason and response.get("systemMessage") == reason, response


def test_every_harness_blocks_a_denied_prompt():
    """Each can stop a prompt; platforms.py names the evidence beside each protocol."""
    blocking = {p.name for p in hook_platforms() if "UserPromptSubmit" in p.hook_protocol.context_events_with_block_decision}
    assert blocking == {p.name for p in hook_platforms()}, blocking


@pytest.mark.parametrize("cli_type", sorted(p.name for p in hook_platforms()))
def test_the_cost_notice_reaches_the_user_and_never_the_model(clock, cli_type):
    session = armed(PI_NO_LIFETIME, cli_type, mode="warn")
    session.command("ar:cache set age 1h")
    response = session.prompt("Continue with the refactor.")
    assert outcome(response) == "notice", response
    assert model_text(response) == "", f"{cli_type} put the cost notice in the model's context: {response}"


def test_antigravity_stops_the_turn_and_survives_a_second_filtering():
    """The hook client filters what the daemon already filtered, as PreInvocation."""
    from autorun.core import validate_hook_response

    denied = EventContext(session_id="agy", event="UserPromptSubmit", prompt="hi", cli_type="antigravity").deny("why")
    assert denied == {"injectSteps": [{"errorMessage": {"userMessage": "why"}}], "terminationBehavior": "terminate"}
    assert validate_hook_response("PreInvocation", denied, "antigravity") == denied


def test_antigravity_ok_sends_the_held_prompt_to_the_model(clock):
    session = armed(PI_NO_LIFETIME, "antigravity")
    session.command("ar:cache set age 1h")
    assert blocked(session.prompt("Continue with the refactor."))
    assert "<held-prompt>\nContinue with the refactor.\n</held-prompt>" in model_text(session.command("ar:cache ok"))


@pytest.mark.parametrize("cli_type", sorted(p.name for p in hook_platforms()))
def test_a_typed_permission_command_is_answered_and_never_blocks_the_prompt(clock, cli_type):
    """Every UserPromptSubmit reply that is not the cache check stays a reply.

    `regex:((a+))+b` is an unsafe regex the /ar:ok handler rejects; the
    quoted form without the prefix is stored as a literal. Both are typed on
    a session whose cache has expired with the check set to block, and
    neither reply may carry a decision. A subagent's copy is refused (the
    user-only rule) and that refusal carries no decision either.
    """
    session = armed(EXPIRED_1H, cli_type) if cli_type in {"claude", "codex", "pi", "prime"} else Session(cli_type)
    for text, wanted in (("/ar:ok 'regex:((a+))+b'", "Unsafe regex"), ("/ar:ok '((a+))+b'", "((a+))+b")):
        reply = session.prompt(text)
        assert not blocked(reply) and "decision" not in reply, f"{text!r} on {cli_type}: {reply}"
        assert wanted in text_of(reply), f"{text!r} on {cli_type} was not answered: {reply}"

    refused = session.prompt("/ar:ok 'git push'", agent_id="subagent-1")
    assert not blocked(refused) and "decision" not in refused, f"the user-only refusal blocks on {cli_type}: {refused}"
    from autorun.core import user_only_refusal

    assert user_only_refusal("/ar:ok", cli_type) in text_of(refused), refused


# ─── handler order on UserPromptSubmit ────────────────────────────────────


def test_the_prompt_check_runs_after_every_state_writing_prompt_handler(clock, monkeypatch):
    """The chain stops at the first response, and the check returns one.

    It is registered last, and when it blocks or warns the task-lifecycle
    prompt handler has already run.
    """
    chain = app.chains["UserPromptSubmit"]
    names = [handler.__name__ for handler in chain]
    assert names[-1] == "cache_guard_prompt_after_expiry", names
    assert "reset_stop_sequence_on_user_prompt" in names, names

    ran = []
    spied = []
    for handler in chain:
        if handler.__name__ == "reset_stop_sequence_on_user_prompt":
            def spy(ctx, _inner=handler):
                ran.append(ctx.prompt)
                return _inner(ctx)
            spied.append(spy)
        else:
            spied.append(handler)
    monkeypatch.setitem(app.chains, "UserPromptSubmit", spied)

    for mode in ("on", "warn"):
        ran.clear()
        response = armed(EXPIRED_1H, mode=mode).prompt("Continue with the refactor.")
        assert EXPIRED_NOTICE in text_of(response), f"{mode}: the check did not respond: {response}"
        assert "Continue with the refactor." in ran, f"{mode}: the task-lifecycle prompt handler did not run"


# ─── modes and the message ────────────────────────────────────────────────


@pytest.mark.parametrize("cli_type", ["claude", "codex", "gemini", "qwen"])
def test_ordinary_prompt_cache_check_executes_zero_sql_writes(
    clock, monkeypatch, cli_type
):
    from autorun import session_manager as sm

    monkeypatch.setitem(sm._CONFIG, "state_backend", "sqlite")
    sm._reset_for_testing()
    store = sm.get_session_manager()._store
    statements = []
    real_connect = store._connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    # Warn mode records nothing; a held prompt (the default) stores one digest
    # so that resending its text passes.
    session = Session(cli_type, EXPIRED_1H)
    session.command("ar:cache warn")
    monkeypatch.setattr(store, "_connect", connect)
    response = session.prompt("Continue with the refactor.")
    assert EXPIRED_NOTICE in text_of(response)
    writes = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
    ]
    assert writes == []


def test_default_check_on_a_live_cache_executes_zero_sql_writes(clock, monkeypatch):
    from autorun import session_manager as sm

    monkeypatch.setitem(sm._CONFIG, "state_backend", "sqlite")
    sm._reset_for_testing()
    store = sm.get_session_manager()._store
    statements = []
    real_connect = store._connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(store, "_connect", connect)
    response = Session("claude", FRESH_1H).prompt("Continue with the refactor.")  # nothing stored, cache live
    assert outcome(response) == "silent", response
    writes = [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]
    assert writes == [], f"an ordinary prompt on a live cache wrote state: {writes}"


def test_warn_mode_tells_and_never_blocks(clock):
    response = armed(EXPIRED_1H, mode="warn").prompt("Continue with the refactor.")
    assert not blocked(response), f"warn mode blocked: {response}"
    assert EXPIRED_NOTICE in text_of(response), f"warn mode said nothing: {response}"


def test_the_prompt_time_message_names_its_switches_and_no_tool_time_hint(clock):
    response = armed(EXPIRED_1H).prompt("Continue with the refactor.")
    assert blocked(response), response
    text = text_of(response)
    for wanted in (EXPIRED_NOTICE, "/ar:cache warn", "/ar:cache set expired-min-tokens", RESEND_LINE):
        assert wanted in text, f"the block message lacks {wanted!r}: {text}"
    leaked = [hint for hint in TOOL_TIME_HINTS if hint in text]
    assert leaked == [], f"the prompt-time message carries tool-time hints {leaked}: {text}"


def test_an_expired_prompt_is_held_when_the_user_has_stored_nothing(clock):
    """A notice recorded before the request goes out cannot stop it, so the
    default holds the prompt (2026-11-18: 741K tokens re-written 341 ms after a notice)."""
    assert CONFIG["cache_guard_expired_prompt_action"] == "block"
    session = Session("claude", EXPIRED_1H)  # no /ar:cache command, here or globally
    response = session.prompt("Continue with the refactor.")
    assert blocked(response), f"an expired 250k-token cache was not held by default: {response}"
    assert RESEND_LINE in text_of(response), response
    assert not blocked(session.prompt("Continue with the refactor.")), "resending the held text was blocked again"


def test_status_says_where_a_toggle_without_an_action_holds(clock):
    from autorun import cache_guard

    session = Session("claude", EXPIRED_1H)
    with cache_guard.session_state(session.id) as stored:
        stored[cache_guard._TOGGLE_KEY] = {"enabled": True}
    assert "hold in Claude Code terminal and desktop; warn elsewhere" in text_of(session.command("ar:cache status"))
    session.command("ar:cache on")
    status = text_of(session.command("ar:cache status"))
    assert "prompt-time expiry check: block" in status and "warn elsewhere" not in status


@pytest.mark.parametrize(
    ("cli_type", "entrypoint", "setting", "expected"),
    [
        ("claude", "cli", None, "hold"),
        ("claude", "claude-desktop", None, "hold"),
        ("claude", "t3-code", None, "hold"),
        ("claude", "sdk-ts", None, "notice"),
        ("claude", None, None, "notice"),
        ("claude", "t3-code", "on", "hold"),
        ("claude", "t3-code", "global on", "hold"),
        # A toggle from before the prompt action was stored records only
        # `enabled`; it is not a request to hold.
        ("claude", "sdk-ts", "stored without an action", "notice"),
        ("claude", "cli", "stored without an action", "hold"),
        ("claude", "t3-code", "block in the config file", "hold"),
        ("codex", None, "block in the config file", "hold"),
        ("codex", "cli", None, "notice"),
        ("pi", "cli", None, "notice"),
    ],
)
def test_default_hold_follows_the_forwarded_entrypoint(clock, monkeypatch, capsys, cli_type, entrypoint, setting, expected):
    from autorun.__main__ import run_direct

    path = FIXTURES.parents[2] / "hooks" / "hook_entry.py"
    spec = importlib.util.spec_from_file_location("hook_entry_cache_expiry", path)
    assert spec and spec.loader
    hook_entry = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, hook_entry)
    spec.loader.exec_module(hook_entry)
    monkeypatch.setattr(hook_entry, "explicit_event_name", lambda: None)
    env_name = "CLAUDE_CODE_ENTRYPOINT"
    if entrypoint is None:
        monkeypatch.delenv(env_name, raising=False)
    else:
        monkeypatch.setenv(env_name, entrypoint)

    transcript = {"pi": PI_NO_LIFETIME, "codex": CODEX_ROLLOUT}.get(cli_type, EXPIRED_1H)
    payload = {
        "session_id": f"cache-entrypoint-{uuid.uuid4().hex}",
        "hook_event_name": "UserPromptSubmit",
        "transcript_path": str(transcript),
        "prompt": "Continue with the refactor.",
    }
    prepared = hook_entry.prepare_hook_payload(payload, cli_type)
    # Only the prepared frame, not the receiving process's environment, is evidence.
    monkeypatch.delenv(env_name, raising=False)
    if setting == "stored without an action":
        from autorun import cache_guard

        with cache_guard.session_state(prepared["session_id"]) as stored:
            stored[cache_guard._TOGGLE_KEY] = {"enabled": True}
    elif setting == "block in the config file":
        from autorun import cache_guard

        monkeypatch.setattr(
            cache_guard, "read_user_config", lambda: {"cache_guard_expired_prompt_action": "block"})
    elif setting:
        run_direct({**prepared, "prompt": f"/ar:cache {setting}"})
        assert "enabled" in capsys.readouterr().out
    run_direct(prepared)
    response = json.loads(capsys.readouterr().out)
    assert outcome(response) == expected, response
    if cli_type == "claude" and expected == "notice":
        assert "/ar:cache on" in text_of(response), response


def test_a_prompt_frame_without_a_transcript_path_uses_the_last_reading(clock, capsys):
    """The prompt check reads the transcript afresh; a frame that names no
    transcript cannot be read, and the reading from the frame before it is
    still the session's last response."""
    from autorun.__main__ import run_direct

    frame = {
        "session_id": f"cache-no-path-{uuid.uuid4().hex}",
        "hook_event_name": "UserPromptSubmit",
        "transcript_path": str(EXPIRED_1H),
        "prompt": "Continue with the refactor.",
        "cli_type": "claude",
    }
    run_direct(frame)
    assert outcome(json.loads(capsys.readouterr().out)) == "notice"
    run_direct({key: value for key, value in frame.items() if key != "transcript_path"})
    assert outcome(json.loads(capsys.readouterr().out)) == "notice"


def test_an_override_that_expires_while_waiting_for_the_state_lock_is_not_used(clock, monkeypatch):
    from contextlib import contextmanager

    from autorun import cache_guard

    session = f"cache-late-{uuid.uuid4().hex}"
    cache_guard.grant_override(session, ttl_seconds=1.0, uses=1)
    real_state = cache_guard.session_state

    @contextmanager
    def slow_lock(session_id):
        clock.now += 2.0  # the grant ran out while this call waited
        with real_state(session_id) as state:
            yield state

    monkeypatch.setattr(cache_guard, "session_state", slow_lock)
    assert cache_guard._consume_by_call_id(session, "any-call") is False


@pytest.mark.parametrize("cli_type", sorted(p.name for p in hook_platforms()))
def test_the_message_names_how_to_turn_it_off_in_the_harnesss_spelling(clock, cli_type):
    from autorun.platforms import command_display_prefix

    session = armed(PI_NO_LIFETIME, cli_type)
    session.command("ar:cache set age 1h")
    text = text_of(session.prompt("Continue with the refactor."))
    prefix = command_display_prefix(cli_type)
    for command in ("cache off", "cache global off"):
        assert f"{prefix}{command}" in text, f"{cli_type}: no {prefix}{command} in {text}"
    assert prefix == "/ar:" or "/ar:" not in text, f"{cli_type} shows the canonical spelling: {text}"
    assert ("/clear" in text) == (cli_type == "claude"), text
    assert "start a new session" in text.lower() and "combine requests" in text, text
    assert "Stop the check in every session:" not in text, text
    assert "prompt caching stays on" in text, f"{cli_type}: 'off' reads as disabling caching: {text}"


def test_the_hold_message_puts_each_command_alone_on_a_line_to_copy(clock):
    reason = Session("claude", EXPIRED_1H).prompt("Continue with the refactor.")["reason"]
    lines = [line.strip() for line in reason.splitlines()]
    for command in ("/ar:cache ok", "/ar:cache off", "/ar:cache global off", "/ar:cache warn", "/clear",
                    "/ar:cache set expired-min-tokens 400k"):
        assert command in lines, f"{command!r} is not alone on a line: {reason}"
    assert next(i for i, line in enumerate(lines) if RESEND_LINE in line) < lines.index("/ar:cache ok"), reason
    assert len(lines) <= 20, f"the hold message grew to {len(lines)} lines: {reason}"


@pytest.mark.parametrize("scope", ["", "global "])
def test_status_does_not_label_explicit_off_as_default(clock, scope):
    session = Session("claude", EXPIRED_1H)
    session.command(f"ar:cache {scope}off")
    status = text_of(session.command(f"ar:cache {scope}status"))
    assert "disabled" in status and "prompt-time expiry check: off" in status, status
    assert "(default)" not in status, status


def test_a_command_typed_while_expired_gets_through(clock):
    session = armed(EXPIRED_1H)
    assert blocked(session.prompt("Continue with the refactor.")), "control: the expired cache did not block"
    reply = session.command("ar:cache off")
    assert "disabled" in text_of(reply), f"/ar:cache off did not run: {reply}"
    assert "prompt caching stays on" in text_of(reply), f"/ar:cache off reads as disabling caching: {reply}"
    after = session.prompt("Now update the changelog.")
    assert not blocked(after), f"/ar:cache off did not switch the prompt check off: {after}"


# ─── timed toggles ────────────────────────────────────────────────────────


def _default_action() -> str:
    action = CONFIG.get("cache_guard_expired_prompt_action")
    assert action in {"block", "warn"}, f"CONFIG cache_guard_expired_prompt_action is {action!r}"
    return action


def test_off_for_an_hour_with_nothing_stored_returns_to_the_config_default(clock):
    default = _default_action()
    session = Session("claude", EXPIRED_1H)  # nothing stored, here or globally
    session.command("ar:cache off 1h")
    during = session.prompt("Continue with the refactor.")
    assert not blocked(during) and EXPIRED_NOTICE not in text_of(during), f"off 1h did not silence it: {during}"

    clock.now = NOW + 3601
    after = session.prompt("Now update the changelog.")
    assert blocked(after) == (default == "block"), f"after the hour, default {default!r} gave {after}"
    assert EXPIRED_NOTICE in text_of(after), f"after the hour the check is still silent: {after}"


def test_warn_then_off_for_an_hour_returns_to_warn(clock):
    session = armed(EXPIRED_1H, mode="warn")
    session.command("ar:cache off 1h")
    during = session.prompt("Continue with the refactor.")
    assert EXPIRED_NOTICE not in text_of(during), f"off 1h did not silence warn: {during}"

    clock.now = NOW + 3601
    after = session.prompt("Now update the changelog.")
    assert not blocked(after), f"off 1h expired into block instead of the stored warn: {after}"
    assert EXPIRED_NOTICE in text_of(after), f"off 1h expired into off instead of warn: {after}"


@pytest.mark.parametrize(("stored_enabled", "stored_prior"), [(False, True), (True, False), (True, True), (False, False)])
def test_a_timed_toggle_stored_before_rc4_expires_to_its_bool_prior(clock, stored_enabled, stored_prior):
    """rc3 stored `prior` as a bool. After upgrade it still decides the state.

    A bool prior of True means the guard was on, with no prompt action
    stored, so the prompt check takes the CONFIG default; False means off.
    """
    from autorun.cache_guard import _TOGGLE_KEY, is_cache_enabled
    from autorun.session_manager import session_state

    session = Session("claude", EXPIRED_1H)
    with session_state(session.id) as st:
        st[_TOGGLE_KEY] = {"enabled": stored_enabled, "prior": stored_prior, "expires_at": NOW - 60}

    assert is_cache_enabled(session.id) is stored_prior
    response = session.prompt("Continue with the refactor.")
    if stored_prior:
        assert EXPIRED_NOTICE in text_of(response), response
        assert blocked(response) == (_default_action() == "block"), response
    else:
        assert EXPIRED_NOTICE not in text_of(response) and not blocked(response), response


@pytest.mark.parametrize(
    "stored",
    [
        {"enabled": True, "prior": "yes", "expires_at": NOW - 60},
        {"enabled": True, "prior": {"expires_at": NOW - 120}, "expires_at": NOW - 60},
        {"enabled": True, "expires_at": "tomorrow"},
        {"enabled": True, "expired_prompt_action": "explode"},
        ["not", "a", "dict"],
    ],
)
def test_a_malformed_toggle_never_raises(clock, stored):
    from autorun.cache_guard import _TOGGLE_KEY, cache_command
    from autorun.session_manager import session_state

    session = Session("claude", EXPIRED_1H)
    with session_state(session.id) as st:
        st[_TOGGLE_KEY] = stored
    session.prompt("Continue with the refactor.")
    assert "ar:cache" in cache_command("status", session.id)
    assert "enabled" in cache_command("off 1h", session.id) or "disabled" in cache_command("off 1h", session.id)


def test_on_and_status_name_the_four_tests_that_have_data(clock):
    from autorun.cache_guard import cache_command

    sid = f"k9-{uuid.uuid4().hex[:8]}"
    reply = cache_command("on", sid)
    assert "prompt-time expiry check only" in reply, reply
    cache_command("set ratio 0.3", sid)
    assert "prompt-time expiry check only" not in cache_command("on", sid)
    status = cache_command("status", sid)
    assert "prompt-time expiry check: block" in status and "ratio floor" in status, status
    for retired in ("full", "rate-limit", "window ceiling"):
        assert retired not in status, status


# ─── the context-size floor ───────────────────────────────────────────────


def test_expired_min_tokens_sets_the_smallest_context_checked(clock):
    small = armed(SMALL_EXPIRED_1H)
    reply = small.command("ar:cache set expired-min-tokens 0")
    assert "expired-min-tokens" in text_of(reply) and "unknown" not in text_of(reply), reply
    assert blocked(small.prompt("Continue with the refactor.")), "a floor of 0 did not check a 20k context"

    large = armed(EXPIRED_1H)
    large.command("ar:cache set expired-min-tokens 300k")
    assert not blocked(large.prompt("Continue with the refactor.")), "a 300k floor still checked a 250k context"

    unknown = Session("claude").command("ar:cache set no-such-key 5")
    assert "expired-min-tokens" in text_of(unknown), f"the unknown-key reply does not list the valid keys: {unknown}"


def test_the_expiry_test_reads_the_written_lifetime_and_the_floor(clock, tmp_path):
    from autorun.cache_guard import CacheGuardConfig, _expired_trip, _usage_from_assistant, cache_command

    def reading(written: dict, age: float, total: int = 250_000):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW - age))
        usage = {"input_tokens": 3, "cache_read_input_tokens": total - 1003, "cache_creation_input_tokens": 1000}
        if written is not None:
            usage["cache_creation"] = written
        return _usage_from_assistant({"timestamp": stamp}, usage, cli="claude")

    one_hour = {"ephemeral_1h_input_tokens": 1000, "ephemeral_5m_input_tokens": 0}
    five_min = {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 1000}
    both = {"ephemeral_1h_input_tokens": 500, "ephemeral_5m_input_tokens": 500}
    assert [reading(w, 0).cache_lifetime_seconds for w in (one_hour, five_min, both, None)] == [3600, 300, 3600, None]

    default = CacheGuardConfig()
    assert not _expired_trip(reading(one_hour, 3599), default)
    assert _expired_trip(reading(one_hour, 3601), default)
    assert _expired_trip(reading(five_min, 301), default)
    assert not _expired_trip(reading(one_hour, 7200, total=199_999), default), "below the 200k default floor"
    assert _expired_trip(reading(None, 7200), default), "no lifetime and no age set: the 300 s default applies"
    assert not _expired_trip(reading(None, 200), default)
    assert not _expired_trip(reading(None, 1800), CacheGuardConfig(cache_age_max_seconds=3600)), "the user's age beats the default"
    assert _expired_trip(reading(None, 7200), CacheGuardConfig(cache_age_max_seconds=3600))
    assert not _expired_trip(reading(one_hour, 400), default), "a recorded 1 h lifetime beats the 300 s default"
    assert not _expired_trip(None, default)

    sid = f"k3-{uuid.uuid4().hex[:8]}"
    for value, stored in (("0", 0), ("200k", 200_000)):
        reply = cache_command(f"set expired-min-tokens {value}", sid)
        assert "unknown" not in reply and CacheGuardConfig.load(sid).expired_min_tokens == stored, reply
    assert "cannot parse" in cache_command("set expired-min-tokens lots", sid)


# ─── Pi and Prime Agent: no lifetime, so only a user-set age speaks ───────


# ─── OpenCode: the plugin sends the last response's record in the frame ───

# What `client.session.messages` returned in a sanitized session; the last
# entry is an aborted request with zero tokens, which the plugin skips.
OPENCODE_MESSAGES = FIXTURES / "opencode_session_messages_idle_2h_250k_tokens.json"


def opencode_record(idle_seconds: float | None = None, provider: str = "anthropic") -> dict:
    """The fields the plugin sends: the newest assistant message with tokens."""
    info = json.loads(OPENCODE_MESSAGES.read_text())[1]["info"]
    record = {key: info[key] for key in ("providerID", "modelID", "tokens", "time")}
    record["providerID"] = provider
    if idle_seconds is not None:
        record["time"] = {**record["time"], "completed": int((NOW - idle_seconds) * 1000)}
    return record


def opencode_prompt(daemon, session_id: str, prompt: str, record: dict | None) -> dict | None:
    from test_prompt_author_guard import send_frame

    frame = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session_id,
        "prompt": prompt,
        "prompt_author": "user",
        "cli_type": "opencode",
        "cwd": str(FIXTURES),
    }
    if record is not None:
        frame["last_response_usage"] = record
    return send_frame(daemon, frame)


@pytest.fixture
def opencode_daemon(monkeypatch):
    from autorun.core import AutorunDaemon

    monkeypatch.delenv("AUTORUN_SESSION_ID", raising=False)
    monkeypatch.delenv("AUTORUN_USE_IDENTITY", raising=False)
    return AutorunDaemon(app)


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (opencode_record(), "notice"),  # 2 h idle, 250k tokens, 5 m guess
        (opencode_record(idle_seconds=120), "silent"),
        (opencode_record(idle_seconds=40 * 60, provider="openai"), "silent"),  # inside the 1 h OpenAI guess
        (opencode_record(provider="openai"), "notice"),
        (None, "silent"),  # no record: nothing to measure
    ],
)
def test_an_opencode_frame_record_warns_through_the_daemon(clock, opencode_daemon, record, expected):
    session_id = f"opencode-{uuid.uuid4().hex[:10]}"
    response = opencode_prompt(opencode_daemon, session_id, "Continue with the refactor.", record)
    assert outcome(response) == expected, response
    if expected == "notice":
        lifetime = "1 h" if record["providerID"] == "openai" else "5 m"
        assert f"assuming a {lifetime} lifetime" in text_of(response), response


def test_opencode_holds_after_the_user_switches_holding_on(clock, opencode_daemon):
    """The plugin stops the prompt and shows the reason itself (test_opencode_bridge.py)."""
    session_id = f"opencode-{uuid.uuid4().hex[:10]}"
    opencode_prompt(opencode_daemon, session_id, "ar:cache on", None)
    opencode_prompt(opencode_daemon, session_id, "ar:cache set age 1h", None)
    response = opencode_prompt(opencode_daemon, session_id, "Continue with the refactor.", opencode_record())
    assert outcome(response) == "hold" and RESEND_LINE in text_of(response), response
    resent = opencode_prompt(opencode_daemon, session_id, "Continue with the refactor.", opencode_record())
    assert not blocked(resent), resent


@pytest.mark.parametrize("cli_type", ["pi", "prime"])
def test_pi_record_without_lifetime_guesses_five_minutes_until_age_is_set(clock, cli_type):
    guess = armed(PI_NO_LIFETIME, cli_type).prompt("Continue with the refactor.")
    assert not blocked(guess), guess
    assert "assuming a 5 m lifetime" in text_of(guess), f"{cli_type}: a guessed lifetime is not labelled: {guess}"
    assert "cache set age 1h" in text_of(guess), "the guess does not say how to set the real lifetime"

    session = armed(PI_NO_LIFETIME, cli_type)
    session.command("ar:cache set age 1h")
    response = session.prompt("Continue with the refactor.")
    # A set age is not a guess, so this opted-in session's typed prompt is held.
    assert outcome(response) == "hold", f"{cli_type}: {response}"
    assert "assuming" not in text_of(response), response

    young = armed(PI_NO_LIFETIME, cli_type)
    young.command("ar:cache set age 3h")
    assert outcome(young.prompt("Continue with the refactor.")) == "silent", "the 2 h-old record is inside a 3 h age"


def _pi_openai_record(tmp_path: Path, idle_minutes: int | None) -> Path:
    """PI_NO_LIFETIME answered by openai-codex; None keeps its 2 h idle time."""
    path = tmp_path / f"pi_openai_{idle_minutes}.jsonl"
    rows = []
    for line in PI_NO_LIFETIME.read_text().splitlines():
        row = json.loads(line)
        message = row.get("message") or {}
        if message.get("role") == "assistant":
            message.update(api="openai-codex-responses", provider="openai-codex")
            if idle_minutes is not None:
                row["timestamp"] = datetime.fromtimestamp(NOW - idle_minutes * 60, timezone.utc).isoformat()
        rows.append(json.dumps(row))
    path.write_text("\n".join(rows) + "\n")
    return path


def test_an_openai_backed_pi_record_assumes_one_hour_not_five_minutes(clock, tmp_path):
    """Pi on openai-codex kept its cache after 30-40 idle minutes 91% of the
    time; a 5-minute guess warned falsely. 40 minutes is silent, 2 hours holds."""
    assert outcome(armed(_pi_openai_record(tmp_path, 40), "pi").prompt("Continue with the refactor.")) == "silent"
    late = armed(_pi_openai_record(tmp_path, None), "pi").prompt("Continue with the refactor.")
    # 2 h idle is cache_guard_assumed_hold_factor (2) times the 1 h guess.
    assert outcome(late) == "hold", late
    assert "assuming a 1 h lifetime" in text_of(late), late


def test_antigravity_first_invocation_reads_its_transcript_and_only_warns(clock, tmp_path):
    """Agy's PreInvocation (invocationNum 0) is the prompt event; its common
    field transcriptPath names brain/<id>/.system_generated/logs/transcript.jsonl,
    whose PLANNER_RESPONSE rows carry input_tokens and cache_read_tokens.
    No lifetime is recorded, so the 5-minute guess notices and never holds."""
    from autorun.cache_guard import _read_jsonl_tail
    from autorun.core import normalize_hook_payload

    reading = _read_jsonl_tail(str(ANTIGRAVITY_NO_LIFETIME), max_bytes=65536, cli="antigravity")
    assert (reading.total_input_tokens, reading.cache_read_tokens) == (250_000, 240_300), reading
    assert reading.cache_age_seconds == 2 * 3600 and reading.cache_lifetime_seconds is None, reading

    for mode in ("on", "warn"):
        session = armed(ANTIGRAVITY_NO_LIFETIME, "antigravity", mode=mode)
        normalized = normalize_hook_payload({
            "cli_type": "antigravity", "hook_event_name": "PreInvocation", "conversationId": session.id,
            "invocationNum": 0, "initialNumSteps": 4, "lastUserInput": "Continue with the refactor.",
            "transcriptPath": str(ANTIGRAVITY_NO_LIFETIME), "modelName": "auto",
        })
        assert (normalized["hook_event_name"], normalized["session_id"]) == ("UserPromptSubmit", session.id)
        response = app.dispatch(EventContext(
            session_id=normalized["session_id"], event=normalized["hook_event_name"], prompt=normalized["prompt"],
            cli_type=normalized["cli_type"], transcript_path=normalized["transcript_path"], store=session.store,
        ))
        assert outcome(response) == "notice" and "assuming a 5 m lifetime" in text_of(response), (mode, response)


def _codex_rollout(tmp_path: Path, idle_minutes: int | None = None, compacted: bool = False) -> Path:
    """The Codex fixture, its last response `idle_minutes` before NOW, optionally
    followed by what Codex 0.174 writes on compaction: a `compacted` item and a
    `token_count` reporting 0 input."""
    rows = [json.loads(line) for line in CODEX_ROLLOUT.read_text().splitlines()]
    if idle_minutes is not None:
        stamp = datetime.fromtimestamp(NOW - idle_minutes * 60, timezone.utc).isoformat()
        for row in rows[3:]:
            row["timestamp"] = stamp
    if compacted:
        info = rows[-1]["payload"]["info"]
        zero = {key: 0 for key in info["last_token_usage"]}
        rows.append({"timestamp": "2026-11-11T10:01:00.000Z", "type": "compacted",
                     "payload": {"message": "", "replacement_history": []}})
        rows.append({"timestamp": "2026-11-11T10:01:00.010Z", "type": "event_msg", "payload": {
            "type": "token_count", "info": {**info, "last_token_usage": zero}}})
    path = tmp_path / f"codex_{idle_minutes}_{compacted}.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return path


def test_codex_reads_its_rollout_token_count(clock):
    """`input_tokens` already holds the cached tokens, so it is the whole context."""
    from autorun import cache_guard

    reading = cache_guard._read_jsonl_tail(str(CODEX_ROLLOUT), max_bytes=65536, cli="codex")
    assert reading is not None
    assert (reading.total_input_tokens, reading.cache_read_tokens, reading.cache_creation_tokens) == (250_000, 247_997, 0)
    assert reading.cache_age_seconds == 2 * 3600 and reading.cache_lifetime_seconds is None
    assert reading.assumed_lifetime_seconds == CONFIG["cache_guard_openai_assumed_lifetime_seconds"]


@pytest.mark.parametrize(("idle_minutes", "compacted", "mode", "expected"), [
    (None, False, None, "notice"),  # no entrypoint tells a typed Codex prompt from an agent's
    (None, False, "on", "hold"),    # idle 2 h, twice the assumed 1 h
    (40, False, "on", "silent"),
    (None, True, "on", "silent"),   # compaction: no reading until the next response
])
def test_codex_prompt_after_expiry(clock, tmp_path, idle_minutes, compacted, mode, expected):
    transcript = _codex_rollout(tmp_path, idle_minutes, compacted)
    session = armed(transcript, "codex", mode) if mode else Session("codex", transcript)
    response = session.prompt("Continue with the refactor.")
    assert outcome(response) == expected, response
    if expected == "notice":
        assert "assuming a 1 h lifetime" in text_of(response), response


def test_a_guessed_lifetime_never_holds_a_prompt_even_where_holding_works(clock, tmp_path):
    """Claude can hold a prompt, but a row with no written lifetime is no evidence of expiry."""
    stripped = tmp_path / "claude_no_lifetime.jsonl"
    rows = []
    for line in EXPIRED_1H.read_text().splitlines():
        row = json.loads(line)
        ((row.get("message") or {}).get("usage") or {}).pop("cache_creation", None)
        rows.append(json.dumps(row))
    stripped.write_text("\n".join(rows) + "\n")
    session = armed(stripped)
    response = session.prompt("Continue with the refactor.")
    assert outcome(response) == "notice" and "assuming a 5 m lifetime" in text_of(response), response
    assert not blocked(session.prompt("Continue with the refactor.")), "a guess held a prompt"


def test_the_default_lifetime_guess_can_be_switched_off(clock, monkeypatch):
    from autorun.config import CONFIG

    monkeypatch.setitem(CONFIG, "cache_guard_default_lifetime_seconds", 0)
    assert EXPIRED_NOTICE not in text_of(armed(PI_NO_LIFETIME, "pi").prompt("Continue with the refactor."))


_PI_PROMPT_DRIVER = '''import extension from "__EXTENSION__";
const handlers = new Map();
const commands = new Map();
const notices = [], editor = [], sent = [];
const pi = {
  registerCommand(name, value) { commands.set(name, value); },
  registerTool() {}, on(name, handler) { handlers.set(name, handler); },
  getActiveTools() { return []; },
  sendMessage(message, options) { sent.push({ content: message.content, triggerTurn: options?.triggerTurn }); },
};
extension(pi);
const ctx = {
  cwd: "/sandbox", mode: __MODE__, isIdle: () => true, hasPendingMessages: () => false,
  ui: { notify(message, level) { notices.push({ message, level }); }, setEditorText(text) { editor.push(text); } },
  sessionManager: {
    getSessionId: () => __SESSION__, getSessionFile: () => __TRANSCRIPT__,
    getBranch: () => [], buildSessionContext: () => ({ messages: [] }),
  },
};
const input = (text, source) => handlers.get("input")({ type: "input", text, source }, ctx);
const start = async (prompt) => (await handlers.get("before_agent_start")({ prompt }, ctx)) ?? null;
const text = "Continue with the refactor.";
const results = {};
__STEPS__
console.log(JSON.stringify({ results, notices, editor, sent }));
'''


def _drive_pi_prompts(tmp_path, cli_type: str, mode: str, steps: str, frame_count: int):
    """Pi's extension against autorun's real daemon, on a 2 h idle OpenAI-backed record."""
    from autorun.core import AutorunDaemon
    from test_pi_bridge import _run_pi_adapter_driver
    from test_prompt_author_guard import send_frame

    daemon = AutorunDaemon(app)
    script = (
        _PI_PROMPT_DRIVER.replace("__MODE__", json.dumps(mode))
        .replace("__SESSION__", json.dumps(f"pi-hold-{cli_type}-{uuid.uuid4().hex[:10]}"))
        .replace("__TRANSCRIPT__", json.dumps(str(_pi_openai_record(tmp_path, None))))
        .replace("__STEPS__", steps)
    )
    return _run_pi_adapter_driver(
        tmp_path, [lambda frame: send_frame(daemon, frame) or {}] * frame_count, script, cli_type=cli_type)


needs_js = pytest.mark.skipif(
    shutil.which("bun") is None and shutil.which("node") is None, reason="Bun or Node.js runs the Pi extension")


@needs_js
@pytest.mark.parametrize("cli_type", ["pi", "prime"])
def test_pi_holds_a_typed_prompt_at_input_and_its_resend_runs_the_prompt_chain_once(clock, tmp_path, monkeypatch, cli_type):
    """Pi's `input` event is the one place a prompt can still be dropped, so
    the user's typed prompt is checked there and held; its text goes back in
    the editor, and the resend passes. The following before_agent_start reuses
    the input-time answer, and RPC input is never checked at input time."""
    monkeypatch.delenv("AUTORUN_SESSION_ID", raising=False)
    output, frames = _drive_pi_prompts(tmp_path, cli_type, "tui", '''
results.held = await input(text, "interactive");
results.resent = await input(text, "interactive");
results.started = await start(text);
results.rpc = await input("Run the nightly job.", "rpc");
results.rpcStarted = await start("Run the nightly job.");
''', frame_count=3)
    results = output["results"]
    assert results["held"] == {"action": "handled"}, output
    (notice,) = output["notices"]
    assert notice["level"] == "warning" and "held this prompt" in notice["message"], notice
    assert output["editor"] == ["Continue with the refactor."], "the held text was not put back for a resend"
    assert results["resent"] == {"action": "continue"} and results["rpc"] == {"action": "continue"}, results

    held, resent, rpc = frames
    for frame in (held, resent):
        assert (frame["prompt_author"], frame["harness_entrypoint"]) == ("user", "tui"), frame
    # before_agent_start sent nothing for the resend: the input-time answer stands.
    assert (rpc["prompt"], rpc["prompt_author"]) == ("Run the nightly job.", "automation"), rpc
    assert "harness_entrypoint" not in rpc, rpc


@needs_js
def test_pi_print_mode_only_tells_and_ok_after_a_tui_hold_sends_the_held_prompt(clock, tmp_path, monkeypatch):
    """Print mode's prompt also arrives as `interactive`, but no one is at an
    editor to resend it: it gets the notice and is sent. In the TUI,
    `/ar cache ok` after a hold starts a turn carrying the held text."""
    monkeypatch.delenv("AUTORUN_SESSION_ID", raising=False)
    (tmp_path / "print").mkdir()
    (tmp_path / "tui").mkdir()
    printed, _frames = _drive_pi_prompts(tmp_path / "print", "pi", "print", '''
results.input = await input(text, "interactive");
results.stderr = [];
process.stderr.write = (line) => { results.stderr.push(line); return true; };
results.started = (await start(text)) ?? null;
''', frame_count=1)
    assert printed["results"]["input"] == {"action": "continue"}, printed
    # The user reads it; the model and the run's stdout do not get it.
    assert printed["results"]["started"] is None and "cost notice, prompt sent" in printed["results"]["stderr"][0], printed

    tui, _frames = _drive_pi_prompts(tmp_path / "tui", "pi", "tui", '''
results.held = await input(text, "interactive");
await commands.get("ar").handler("cache ok", ctx);
''', frame_count=2)
    assert tui["results"]["held"] == {"action": "handled"}, tui
    (turn,) = tui["sent"]
    assert turn["triggerTurn"] is True and "<held-prompt>\nContinue with the refactor.\n</held-prompt>" in turn["content"], tui


@pytest.mark.parametrize("cli_type", sorted(p.name for p in hook_platforms()))
def test_cache_on_holds_or_warns_and_offers_a_resend_only_when_it_holds(clock, cli_type):
    can_block = "UserPromptSubmit" in PLATFORMS[cli_type].hook_protocol.context_events_with_block_decision
    session = armed(PI_NO_LIFETIME, cli_type, mode="on")
    session.command("ar:cache set age 1h")
    response = session.prompt("Continue with the refactor.")
    text = text_of(response)
    assert EXPIRED_NOTICE in text, f"{cli_type} said nothing: {response}"
    assert blocked(response) == can_block, f"{cli_type}: {response}"
    assert (RESEND_LINE in text) == can_block, f"{cli_type} offers a resend it cannot honour: {text}"


# ─── cost bound ───────────────────────────────────────────────────────────


def _transcript_with_garbage_head(path: Path, head_bytes: int = 100 * 1_000_000) -> Path:
    """A file of `head_bytes` zero bytes (no line is JSON) ending in EXPIRED_1H.

    Written sparse: seeking past the end costs no disk time on any runner.
    """
    with open(path, "wb") as handle:
        handle.seek(head_bytes)
        handle.write(b"\n" + EXPIRED_1H.read_bytes())
    return path


def _prompt_context(transcript: Path) -> EventContext:
    session = armed(transcript)
    return EventContext(
        session_id=session.id,
        event="UserPromptSubmit",
        prompt="Continue with the refactor.",
        cli_type="claude",
        transcript_path=str(transcript),
        store=session.store,
    )


def test_the_check_reads_only_the_tail_of_a_100_mb_transcript(clock, tmp_path, monkeypatch):
    """The cost bound as a property: bytes read, not wall-clock time.

    The reader seeks from the end, so 100 MB of unreadable head is never
    read. The wall-clock measurement lives in test_state_store_benchmark.py,
    where timing runs alone.
    """
    from autorun import cache_guard
    from autorun.cache_guard import CacheGuard

    big = _transcript_with_garbage_head(tmp_path / "big.jsonl")
    assert big.stat().st_size >= 100 * 1_000_000

    read_bytes = []
    real_open = open

    class CountingFile:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._inner.close()
            return False

        def seek(self, *args):
            return self._inner.seek(*args)

        def read(self, *args):
            data = self._inner.read(*args)
            read_bytes.append(len(data))
            return data

    def counting_open(path, mode="r", *args, **kwargs):
        return CountingFile(real_open(path, mode, *args, **kwargs))

    monkeypatch.setattr(cache_guard, "open", counting_open, raising=False)
    ctx = _prompt_context(big)
    result = CacheGuard.from_ctx(ctx).check_prompt_after_expiry(ctx)
    assert blocked(result), f"the 100 MB transcript ending in an expired record did not block: {result}"
    bound = CONFIG["cache_guard_jsonl_scan_bytes"] + CONFIG["cache_guard_jsonl_retry_bytes"]
    assert read_bytes and sum(read_bytes) <= bound, f"read {sum(read_bytes):,} bytes of a 100 MB file (bound {bound:,})"


# ─── Gemini CLI and Qwen Code transcripts ─────────────────────────────────
# Shapes from Gemini CLI 0.51 (chunk recordMessageTokens: tokens.input =
# promptTokenCount, which includes tokens.cached; a message line is appended
# again once its tokens arrive; `$set` lines rewrite messages) and from
# Qwen Code's chatRecordingService (assistant record with usageMetadata and
# an ISO timestamp). No local Qwen transcript exists, so its fixture is built
# from that source, not from a captured file.


def _iso(idle_seconds: float) -> str:
    return datetime.fromtimestamp(NOW - idle_seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _gemini_jsonl(path: Path, idle_seconds: float, as_set: bool) -> Path:
    header = {"sessionId": "s1", "projectHash": "h" * 64, "startTime": _iso(idle_seconds + 60), "kind": "main"}
    user = {"id": "u1", "timestamp": _iso(idle_seconds + 30), "type": "user", "content": [{"text": "Describe the module."}]}
    answer = {"id": "g1", "timestamp": _iso(idle_seconds), "type": "gemini", "content": "Done.", "thoughts": [],
              "tokens": {"input": 250_000, "output": 40, "cached": 247_000, "thoughts": 10, "tool": 0, "total": 250_050},
              "model": "gemini-test"}
    pending = {k: v for k, v in answer.items() if k != "tokens"}
    rows = [header, {"$set": {"messages": [user], "lastUpdated": user["timestamp"]}}, pending]
    rows += [{"$set": {"messages": [answer]}}] if as_set else [answer]
    rows.append({"$set": {"lastUpdated": answer["timestamp"]}})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def _gemini_legacy_json(path: Path, idle_seconds: float) -> Path:
    messages = [
        {"id": "u1", "timestamp": _iso(idle_seconds + 30), "type": "user", "content": "Describe the module."},
        {"id": "g1", "timestamp": _iso(idle_seconds), "type": "gemini", "content": "Done.",
         "thoughts": [{"subject": "s", "description": "d", "timestamp": _iso(idle_seconds + 1)}],
         "tokens": {"input": 250_000, "output": 40, "cached": 247_000, "thoughts": 10, "tool": 0, "total": 250_050},
         "model": "gemini-test"},
    ]
    path.write_text(json.dumps({"sessionId": "s1", "messages": messages}, indent=2))
    return path


def _qwen_jsonl(path: Path, idle_seconds: float) -> Path:
    rows = [
        {"uuid": "a", "type": "user", "timestamp": _iso(idle_seconds + 30), "message": {"role": "user", "parts": [{"text": "Describe the module."}]}},
        {"uuid": "b", "type": "assistant", "timestamp": _iso(idle_seconds), "model": "qwen-test",
         "message": {"role": "model", "parts": [{"text": "Done."}]},
         "usageMetadata": {"promptTokenCount": 250_000, "candidatesTokenCount": 40, "cachedContentTokenCount": 247_000,
                           "totalTokenCount": 250_040}},
        {"uuid": "c", "type": "system", "subtype": "ui_telemetry", "timestamp": _iso(idle_seconds)},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


@pytest.mark.parametrize("cli_type, build", [
    ("gemini", lambda p, idle: _gemini_jsonl(p, idle, as_set=False)),
    ("gemini", lambda p, idle: _gemini_jsonl(p, idle, as_set=True)),
    ("gemini", lambda p, idle: _gemini_legacy_json(p.with_suffix(".json"), idle)),
    ("qwen", _qwen_jsonl),
])
def test_gemini_and_qwen_transcripts_speak_when_expired_and_stay_silent_when_fresh(clock, tmp_path, cli_type, build):
    stale = armed(build(tmp_path / "stale.jsonl", 7200), cli_type).prompt("Continue with the refactor.")
    # Past twice the 30-minute Gemini guess `on` holds; the generic guess never does.
    assert outcome(stale) == ("hold" if cli_type == "gemini" else "notice"), f"{cli_type}: an expired 250k-token context was not reported: {stale}"
    guess = "assuming a 30 m lifetime" if cli_type == "gemini" else "assuming a 5 m lifetime"
    assert guess in text_of(stale), f"{cli_type} records no lifetime: the notice must name its guess: {stale}"
    fresh = armed(build(tmp_path / "fresh.jsonl", 60), cli_type).prompt("Continue with the refactor.")
    assert outcome(fresh) == "silent", f"{cli_type}: a 1-minute-old cache was reported: {fresh}"
    if cli_type == "gemini":
        # Measured: 72% of Gemini requests still read the cache after 5-10 idle minutes.
        quiet = armed(build(tmp_path / "ten.jsonl", 600), cli_type).prompt("Continue with the refactor.")
        assert outcome(quiet) == "silent", f"a 10-minute Gemini idle warned under the 30 m guess: {quiet}"


def test_gemini_counts_cached_tokens_inside_the_prompt_total(clock, tmp_path):
    from autorun.cache_guard import _read_jsonl_tail

    reading = _read_jsonl_tail(str(_gemini_jsonl(tmp_path / "g.jsonl", 7200, as_set=True)), max_bytes=65536, cli="gemini")
    assert (reading.total_input_tokens, reading.cache_read_tokens) == (250_000, 247_000)
    assert reading.responded_at == NOW - 7200
