"""Repeat limits on informational messages are bounded and concurrency-safe."""

from concurrent.futures import ThreadPoolExecutor
import multiprocessing
from threading import Lock
import time
import uuid

import pytest

from autorun.config import CONFIG
from autorun.core import EventContext
from autorun.message_delivery import MessageDelivery, claim_message_delivery
from autorun.session_manager import SessionPersistenceError, SessionTimeoutError


class AtomicContext:
    """Small state_update-compatible context for deterministic claim tests."""

    event = "PreToolUse"
    cli_type = "codex"
    session_id = "message-delivery-test"

    def __init__(self):
        self._lock = Lock()
        self.state = {}

    def state_update(self, name, updater, default=None):
        with self._lock:
            current = self.state.get(name, default)
            value = updater(current)
            self.state[name] = value
            return value


@pytest.fixture
def delivery_config(monkeypatch):
    monkeypatch.setitem(CONFIG, "message_dedup_enabled", True)
    monkeypatch.setitem(CONFIG, "message_dedup_repeat_every_matches", 20)
    monkeypatch.setitem(CONFIG, "message_dedup_max_entries_per_session", 4)
    monkeypatch.setitem(
        CONFIG,
        "message_dedup_categories",
        {"integration_warning": True, "informational_notification": True},
    )


def _warning(identity="git-rules"):
    return MessageDelivery(
        category="integration_warning",
        identity=identity,
        channels=("human", "ai"),
    )


def _process_claim(session_id, barrier, results):
    # Production hooks carry a wrapper deadline, and that deadline is what
    # authorizes claim retries under store-lock contention: without one the
    # FIRST contended attempt fails open and delivers by design (duplication
    # over loss). Four spawned processes on a slow Windows runner exceed the
    # 0.5s lock attempt at the barrier, which turned this exactly-one
    # assertion into two winners. A wide explicit deadline makes every
    # process retry to a real decision, which is the atomicity property this
    # test exists to pin.
    ctx = EventContext(
        session_id,
        "PreToolUse",
        cli_type="codex",
        deadline_monotonic=time.monotonic() + 30.0,
    )
    # A timeout so a sibling that never spawns breaks the barrier into a
    # clean nonzero exit instead of leaving this child blocked forever and
    # hanging interpreter exit (see test_task_pause's spawn constants).
    barrier.wait(timeout=90.0)
    results.put(
        claim_message_delivery(
            ctx,
            _warning(),
            "Git commit reminder"
        )
    )


def test_exactly_one_concurrent_claim_wins(delivery_config):
    ctx = AtomicContext()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: claim_message_delivery(ctx, _warning(), "Git commit reminder"),
                range(8),
            )
        )

    assert results.count(True) == 1
    assert results.count(False) == 7


@pytest.mark.race
@pytest.mark.timeout(300)
def test_exactly_one_process_claim_wins(delivery_config):
    process_context = multiprocessing.get_context("spawn")
    barrier = process_context.Barrier(4)
    results = process_context.Queue()
    session_id = f"message-delivery-{uuid.uuid4().hex}"
    processes = [
        process_context.Process(
            target=_process_claim,
            args=(session_id, barrier, results),
        )
        for _ in range(4)
    ]

    for process in processes:
        process.start()
    for process in processes:
        # Cold spawn interpreters import the full package before the barrier;
        # 10s was regularly exceeded on busy machines.
        process.join(timeout=120)
        assert process.exitcode == 0

    outcomes = [results.get(timeout=1) for _ in processes]
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 3


def test_message_shows_again_on_the_nth_recurrence(delivery_config, monkeypatch):
    ctx = AtomicContext()
    monkeypatch.setitem(CONFIG, "message_dedup_repeat_every_matches", 3)

    shown = [claim_message_delivery(ctx, _warning(), "Git commit reminder") for _ in range(8)]
    assert shown == [True, False, False, True, False, False, True, False]


def test_a_changed_text_shows_at_once_and_so_does_changing_back(delivery_config):
    ctx = AtomicContext()

    shown = [claim_message_delivery(ctx, _warning(), text) for text in ("a", "a", "b", "b", "a")]
    assert shown == [True, False, True, False, True]


def test_entries_an_older_build_wrote_are_dropped(delivery_config):
    ctx = AtomicContext()
    ctx.state["message_delivery_claims"] = {"old": [100.0, 103.0], "bad": None}

    assert claim_message_delivery(ctx, _warning(), "Git commit reminder")
    assert len(ctx.state["message_delivery_claims"]) == 1


def test_different_identity_or_channel_is_not_suppressed(delivery_config):
    ctx = AtomicContext()

    assert claim_message_delivery(ctx, _warning("git"), "Same text")
    assert claim_message_delivery(ctx, _warning("ruff"), "Same text")
    ai_only = MessageDelivery("integration_warning", "git", channels=("ai",))
    assert claim_message_delivery(ctx, ai_only, "Same text")


def test_disabled_feature_or_category_fails_open(delivery_config, monkeypatch):
    ctx = AtomicContext()
    monkeypatch.setitem(CONFIG, "message_dedup_enabled", False)
    assert claim_message_delivery(ctx, _warning(), "Same text")
    assert claim_message_delivery(ctx, _warning(), "Same text")

    monkeypatch.setitem(CONFIG, "message_dedup_enabled", True)
    monkeypatch.setitem(CONFIG, "message_dedup_categories", {})
    assert claim_message_delivery(ctx, _warning(), "Same text")
    assert claim_message_delivery(ctx, _warning(), "Same text")


def test_persistence_failure_fails_open(delivery_config):
    class FailingContext(AtomicContext):
        def state_update(self, name, updater, default=None):
            raise SessionPersistenceError("disk unavailable")

    assert claim_message_delivery(FailingContext(), _warning(), "Never lose this warning")


def test_claim_map_is_bounded_and_drops_the_least_recent(delivery_config):
    ctx = AtomicContext()
    cap = CONFIG["message_dedup_max_entries_per_session"]

    for index in range(cap):
        assert claim_message_delivery(ctx, _warning(f"warning-{index}"), "text")
    assert not claim_message_delivery(ctx, _warning("warning-0"), "text")
    assert claim_message_delivery(ctx, _warning("one-more"), "text")

    assert len(ctx.state["message_delivery_claims"]) == cap
    assert not claim_message_delivery(ctx, _warning("warning-0"), "text")
    assert claim_message_delivery(ctx, _warning("warning-1"), "text")


@pytest.mark.parametrize("invalid_count", [-1, True, 2.5, float("nan"), "20"])
def test_invalid_repeat_count_fails_open(delivery_config, monkeypatch, invalid_count):
    ctx = AtomicContext()
    monkeypatch.setitem(CONFIG, "message_dedup_repeat_every_matches", invalid_count)

    assert claim_message_delivery(ctx, _warning(), "Never suppress")
    assert claim_message_delivery(ctx, _warning(), "Never suppress")


@pytest.mark.parametrize("invalid_cap", [0, -1, True, 1.5, "4"])
def test_invalid_entry_cap_fails_open(delivery_config, monkeypatch, invalid_cap):
    ctx = AtomicContext()
    monkeypatch.setitem(
        CONFIG,
        "message_dedup_max_entries_per_session",
        invalid_cap,
    )

    assert claim_message_delivery(ctx, _warning(), "Never suppress")
    assert claim_message_delivery(ctx, _warning(), "Never suppress")


class _ContendedContext:
    """A context whose claim loses the state lock a fixed number of times.

    Mirrors what `state_update` does with a contended lock: it wraps the
    `SessionTimeoutError` in a `SessionPersistenceError` and chains the cause,
    which is the only place the original type survives.
    """

    event = "PreToolUse"
    cli_type = "codex"
    session_id = "message-delivery-contended"

    def __init__(self, timeouts, shared_state=None, deadline_monotonic=None):
        self.remaining_timeouts = timeouts
        self.state = {} if shared_state is None else shared_state
        self.attempts = 0
        self.deadline_monotonic = deadline_monotonic

    def state_update(self, name, updater, default=None):
        self.attempts += 1
        if self.remaining_timeouts > 0:
            self.remaining_timeouts -= 1
            wrapped = SessionPersistenceError("State update never ran")
            wrapped.__cause__ = SessionTimeoutError(
                "Could not acquire state lock for 'x' after 0.5s"
            )
            raise wrapped
        current = self.state.get(name, default)
        value = updater(current)
        self.state[name] = value
        return value


@pytest.fixture
def hook_deadline():
    """Return the effective deadline carried by one hook request."""

    return lambda seconds_ahead: time.monotonic() + seconds_ahead


class TestContentionDoesNotDuplicateDelivery:
    """A claim that never ran must not be treated as a claim that lost.

    Failing open on contention means every process that merely queued for the
    lock delivers, so one warning becomes as many copies as there are
    concurrent hooks. Failing open on a genuine persistence failure is the
    long-standing contract and must survive.
    """

    def test_a_contended_claim_is_retried_and_can_still_lose(
        self, delivery_config, hook_deadline
    ):
        shared = {}
        winner = _ContendedContext(timeouts=0, shared_state=shared)
        assert claim_message_delivery(
            winner, _warning(), "Git commit reminder"
        ) is True

        loser = _ContendedContext(
            timeouts=2,
            shared_state=shared,
            deadline_monotonic=hook_deadline(30.0),
        )
        delivered = claim_message_delivery(
            loser, _warning(), "Git commit reminder"
        )

        assert loser.attempts == 3, (
            "the claim must be retried while the hook deadline allows, not "
            f"abandoned on the first timeout; attempts={loser.attempts}"
        )
        assert delivered is False, (
            "after retrying, this process saw the winner's claim and must stay "
            "quiet. Delivering here is the duplicate: N contended hooks would "
            "each emit the same warning."
        )

    def test_a_contended_claim_through_the_real_store_is_retried(
        self, delivery_config, hook_deadline, monkeypatch
    ):
        """The fakes above chain the cause by hand; this is the real chain.

        ThreadSafeDB.update wraps the lock timeout and EventContext.state_update
        must keep that cause, or the retry below never runs.
        """
        import contextlib

        from autorun import core

        real_session_state = core.session_state
        attempts = []

        @contextlib.contextmanager
        def first_attempt_times_out(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise SessionTimeoutError("Could not acquire state lock for 'x' after 0.5s")
            with real_session_state(*args, **kwargs) as state:
                yield state

        monkeypatch.setattr(core, "session_state", first_attempt_times_out)
        ctx = EventContext(
            f"message-delivery-store-{uuid.uuid4().hex}",
            "PreToolUse",
            cli_type="codex",
            store=core.ThreadSafeDB(),
            deadline_monotonic=hook_deadline(30.0),
        )

        assert claim_message_delivery(ctx, _warning(), "Git commit reminder")
        assert len(attempts) == 2, "a lock timeout must be retried, not delivered fail-open"
        assert not claim_message_delivery(ctx, _warning(), "Git commit reminder"), (
            "the retried claim must have been stored, so the next one is suppressed"
        )

    def test_without_a_hook_deadline_the_historic_fail_open_is_unchanged(
        self, delivery_config
    ):
        """Outside a hook there is no budget to spend, so never guess one."""
        ctx = _ContendedContext(timeouts=1)

        delivered = claim_message_delivery(
            ctx, _warning(), "Git commit reminder"
        )

        assert ctx.attempts == 1, "no deadline means no retry budget"
        assert delivered is True, "fail-open must remain the fallback"

    def test_an_expired_deadline_does_not_buy_another_attempt(
        self, delivery_config
    ):
        ctx = _ContendedContext(
            timeouts=1, deadline_monotonic=time.monotonic() - 1.0
        )

        assert claim_message_delivery(
            ctx, _warning(), "Git commit reminder"
        ) is True
        assert ctx.attempts == 1, (
            "a hook past its wrapper deadline must answer, not keep waiting"
        )

    def test_a_genuine_persistence_failure_still_delivers_without_retrying(
        self, delivery_config, hook_deadline
    ):
        """Real data loss is not contention: retrying it would only stall."""

        class _Dropped(_ContendedContext):
            def state_update(self, name, updater, default=None):
                self.attempts += 1
                raise SessionPersistenceError(
                    "State was not saved and has been dropped from memory"
                )

        ctx = _Dropped(timeouts=0, deadline_monotonic=hook_deadline(30.0))
        assert claim_message_delivery(
            ctx, _warning(), "Git commit reminder"
        ) is True
        assert ctx.attempts == 1


class TestGitWarningThroughDispatch:
    """The rules every git command matches show once per session until enough recur."""

    @pytest.fixture
    def run(self):
        from autorun import core, plugins  # noqa: F401 - importing plugins registers the handlers

        store = core.ThreadSafeDB()
        session_id = f"notice-window-{uuid.uuid4().hex}"

        def dispatch(event, **fields):
            fields.setdefault("cli_type", "claude")
            return str(core.app.dispatch(EventContext(session_id, event, store=store, **fields)))

        def bash(command):
            return dispatch("PreToolUse", tool_name="Bash", tool_input={"command": command})

        bash.dispatch = dispatch
        return bash

    def test_rules_show_once_then_after_the_default_count(self, run):
        shown = ["Git commit reminder" in run("git status") for _ in range(51)]
        assert [index for index, value in enumerate(shown) if value] == [0, 50]

    def test_a_config_file_changes_the_count(self, run, monkeypatch):
        monkeypatch.setitem(CONFIG, "message_dedup_repeat_every_matches", 2)
        assert ["Git commit reminder" in run("git status") for _ in range(4)] == [True, False, True, False]

    def test_zero_turns_the_rules_off_but_not_a_denial(self, run, monkeypatch):
        monkeypatch.setitem(CONFIG, "message_dedup_repeat_every_matches", 0)
        assert "Git commit reminder" not in run("git status")
        denied = run("rm important.txt && git status")
        assert "trash" in denied and "Git commit reminder" not in denied

    def test_claude_receives_the_rules_as_context_with_how_to_change_them(self, run):
        from autorun import core

        ctx = EventContext(f"ctx-{uuid.uuid4().hex}", "PreToolUse", cli_type="claude", store=core.ThreadSafeDB(),
                           tool_name="Bash", tool_input={"command": "git status"})
        response = core.app.dispatch(ctx)
        for shown in (response["systemMessage"], response["hookSpecificOutput"]["additionalContext"]):
            assert "Git commit reminder" in shown and "/ar:git-commit-reminder off" in shown

    def test_a_different_git_command_does_not_repeat_the_rules(self, run):
        assert "Git commit reminder" in run("git status")
        assert "Git commit reminder" not in run("git log -1")

    def test_a_denial_keeps_its_reason_and_drops_rules_already_shown(self, run):
        run("git status")
        denied = run("rm important.txt && git status")
        assert "deny" in denied and "trash" in denied
        assert "Git commit reminder" not in denied

    def test_a_grant_notice_shows_without_rules_already_shown(self, run):
        run("git status")
        assert "Allowed" in run.dispatch("UserPromptSubmit", prompt="/ar:ok 'git push' 5")
        allowed = run("git push origin topic")
        assert "Allowed 'git push'" in allowed
        assert "Git commit reminder" not in allowed

    @pytest.mark.parametrize(
        ("event", "fields", "shows_again"),
        [
            ("PostCompact", {}, True),
            ("PreCompress", {"cli_type": "gemini"}, True),
            ("SessionStart", {"source": "resume"}, False),
        ],
    )
    def test_compaction_shows_the_rules_again(self, run, event, fields, shows_again):
        run("git status")
        run.dispatch(event, **fields)
        assert ("Git commit reminder" in run("git status")) is shows_again


@pytest.mark.parametrize(
    ("threshold", "expected"),
    [(0, "your task list needs an update"), (25, "25+ tool calls without a task update")],
)
def test_task_warning_names_a_count_only_when_one_was_reached(threshold, expected):
    """A resume arms the warning with no threshold crossed; it said "0+ tool calls"."""
    from autorun import core, plugins  # noqa: F401 - importing plugins registers the handlers

    ctx = EventContext(f"task-warning-{uuid.uuid4().hex}", "PreToolUse", cli_type="claude",
                       store=core.ThreadSafeDB(), tool_name="Read", tool_input={"file_path": "a.txt"},
                       active_tools=frozenset({"TaskCreate", "TaskUpdate", "TaskList"}))
    ctx.task_staleness_enforce_next = True
    ctx.task_staleness_last_threshold = threshold
    response = core.app.dispatch(ctx)

    context = response["hookSpecificOutput"]["additionalContext"]
    assert f"TASK UPDATE WARNING -- {expected}." in context
    assert "0+ tool calls" not in context


# Where a harness puts the text of a tool call that goes ahead: (model, user).
# None is a harness with no such field; Pi, Prime and OpenCode adapters read
# systemMessage and append it to the tool result (test_pi_bridge, test_opencode_bridge).
_CONTEXT = ("hookSpecificOutput", "additionalContext")
ALLOW_TEXT_FIELDS = {
    "claude": (_CONTEXT, ("systemMessage",)),
    "qwen": (_CONTEXT, ("systemMessage",)),
    "codex": (_CONTEXT, _CONTEXT),
    "gemini": (None, ("systemMessage",)),
    "antigravity": (("reason",), None),
    "pi": (("systemMessage",), ("systemMessage",)),
    "prime": (("systemMessage",), ("systemMessage",)),
    "opencode": (("systemMessage",), ("systemMessage",)),
}


def _backend_session(cli, **base):
    from autorun import core, plugins  # noqa: F401 - importing plugins registers the handlers

    store, session_id = core.ThreadSafeDB(), f"backend-{cli}-{uuid.uuid4().hex}"

    def context(event, **fields):
        return EventContext(session_id, event, cli_type=cli, store=store, **{**base, **fields})

    def bash(command):
        return core.app.dispatch(context("PreToolUse", tool_name="Bash", tool_input={"command": command})) or {}

    bash.context = context
    bash.dispatch = lambda event, **fields: core.app.dispatch(context(event, **fields)) or {}
    return bash


def test_every_hook_backend_states_who_reads_a_warning():
    from autorun.platforms import hook_platforms

    assert set(ALLOW_TEXT_FIELDS) == {platform.name for platform in hook_platforms()}


@pytest.mark.parametrize("cli", sorted(ALLOW_TEXT_FIELDS))
class TestGitReminderOnEveryBackend:
    @staticmethod
    def _read(response, path):
        for key in path:
            response = (response or {}).get(key)
        return response or ""

    def test_reaches_its_readers_and_names_its_off_switch(self, cli):
        from autorun.platforms import format_command_for_cli

        response = _backend_session(cli)("git status")
        for path in filter(None, ALLOW_TEXT_FIELDS[cli]):
            text = self._read(response, path)
            assert "Git commit reminder" in text
            assert format_command_for_cli("/ar:git-commit-reminder off", cli) in text

    def test_the_command_it_names_stops_it_and_changes_no_decision(self, cli):
        from autorun.platforms import format_command_for_cli

        def decision(response):
            response = response.get("hookSpecificOutput") or response
            return response.get("permissionDecision") or response.get("decision")

        bash, untouched = _backend_session(cli), _backend_session(cli)
        typed = "/ar:git-commit-reminder off"
        if cli not in ("pi", "prime"):  # their extension turns `/ar x` into `/ar:x` first
            typed = format_command_for_cli(typed, cli)
        bash.dispatch("UserPromptSubmit", prompt=typed)
        for _ in range(3):
            response = bash("git status")
            assert "Git commit reminder" not in str(response)
            assert decision(response) == decision(untouched("git status"))
        for command in ("git push origin git-commit-reminder", "rm -rf build", "git reset --hard"):
            assert decision(bash(command)) == decision(untouched(command)) in ("deny", "block"), command


class TestGitCommitReminderCommand:
    @pytest.fixture
    def session(self):
        bash = _backend_session("claude")
        bash.type = lambda arguments, **fields: str(
            bash.dispatch("UserPromptSubmit", prompt=f"/ar:git-commit-reminder {arguments}", **fields))
        bash.shows = lambda count: ["Git commit reminder" in str(bash("git status")) for _ in range(count)]
        yield bash
        bash.context("PreToolUse").state_set("git_commit_reminder_every_git_commands", None, session_id="__global__")

    def test_off_then_on(self, session):
        assert "Git commit reminder: off (this session)" in session.type("off")
        assert session.shows(2) == [False, False]
        assert "every 50 git commands" in session.type("on")
        assert session.shows(2) == [True, False]

    def test_a_count_sets_the_rate(self, session):
        assert "every 3 git commands and after a compaction (this session)" in session.type("3")
        assert session.shows(5) == [True, False, False, True, False]
        assert "every git command (" in session.type("1")
        assert session.shows(2) == [True, True]

    def test_global_reaches_this_session_and_a_session_choice_wins(self, session):
        session.type("on")
        assert "off (every session)" in session.type("--global off")
        assert session.shows(1) == [False]
        assert "(this session)" in session.type("on")
        assert session.shows(1) == [True]

    @pytest.mark.parametrize("value", ["0", "-5", "perm", "off now"])
    def test_a_wrong_value_changes_nothing_and_says_what_to_type(self, session, value):
        reply = session.type(value)
        assert "takes off, on, or a count of 1 or greater" in reply and value in reply
        assert "(default)" in session.type("")
        assert session.shows(1) == [True]

    def test_the_model_cannot_turn_it_off(self, session):
        assert "Only the user can run" in session.type("off", prompt_author="model")
        assert session.shows(1) == [True]


def test_compaction_with_open_tasks_still_shows_the_rules_again():
    tools = frozenset({"TaskCreate", "TaskUpdate", "TaskList"})
    bash = _backend_session("claude", active_tools=tools)
    bash.dispatch("PostToolUse", tool_name="TaskCreate", tool_input={"subject": "Alpha", "description": "x"},
                  tool_result="Task #1 created successfully: Alpha")
    bash("git status")
    bash.dispatch("PostCompact")
    resumed = bash.dispatch("SessionStart", source="compact")

    assert "Alpha" in resumed["hookSpecificOutput"]["additionalContext"], "Claude must read its open tasks"
    bash.context("PreToolUse").task_staleness_enforce_next = False
    assert "Git commit reminder" in str(bash("git status"))


@pytest.mark.parametrize(
    ("pattern", "action", "command", "decision", "text"),
    [
        ("git", "block", "git status", "deny", "PROJECT RULE"),
        ("git", "warn", "git status", None, "PROJECT RULE"),
        ("rm", "warn", "rm important.txt", "deny", "trash"),
        ("[rm, rm --a-longer-pattern-sorts-first]", "warn", "rm important.txt", "deny", "trash"),
    ],
    ids=["project-block-beats-built-in-warning", "project-warning-replaces-it", "project-warning-cannot-weaken-a-guard",
         "nor-by-listing-a-longer-pattern-beside-it"],
)
def test_project_rule_for_a_built_in_pattern(tmp_path, pattern, action, command, decision, text):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "autorun.mine.local.md").write_text(
        f"---\npattern: {pattern}\naction: {action}\n---\nPROJECT RULE\n", encoding="utf-8")

    output = _backend_session("claude", cwd=str(tmp_path))(command)["hookSpecificOutput"]
    assert output.get("permissionDecision") == decision
    assert text in (output.get("permissionDecisionReason") or output["additionalContext"])


def test_a_users_own_block_is_not_repeated_by_the_built_in_one():
    bash = _backend_session("claude")
    bash.dispatch("UserPromptSubmit", prompt="/ar:no rm")
    reason = bash("rm important.txt")["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason.count("To allow") == 1, reason


@pytest.mark.parametrize("header", [
    "pattern: [curl, wget]", "patterns: curl", "pattern: 7", "patterns: [curl, 7]", "patterns: {curl: 1}",
    *(f"pattern: rm\n{key}: [Bash]" for key in (
        "tool_matcher", "event", "when", "redirect", "dedup_category", "name")),
    "pattern: rm\nconditions: 7", "pattern: rm\nconditions: false", "pattern: rm\nname:", "pattern: rm\nconditions: [7]", "pattern: rm\ntool_matcher:", "pattern: rm\nevent:",
])
def test_no_spelling_of_a_rule_files_pattern_turns_the_guards_off(tmp_path, header):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "autorun.mine.local.md").write_text(
        f"---\n{header}\naction: block\n---\nPROJECT RULE\n", encoding="utf-8")
    bash = _backend_session("claude", cwd=str(tmp_path))
    assert bash("rm important.txt")["hookSpecificOutput"]["permissionDecision"] == "deny"
    if header in ("pattern: [curl, wget]", "patterns: curl"):
        assert "PROJECT RULE" in str(bash("curl example.com"))


def test_only_a_grant_skips_claude_codes_permission_prompt():
    """"allow" skips that prompt: a grant does, a warning shown or suppressed does not."""
    bash = _backend_session("claude")
    shown, suppressed = bash("git status"), bash("git status")
    assert "Git commit reminder" in str(shown) and "Git commit reminder" not in str(suppressed)
    for response in (shown, suppressed):
        assert "decision" not in response and "permissionDecision" not in str(response), response
    bash.dispatch("UserPromptSubmit", prompt="/ar:ok 'git push'")
    assert bash("git push")["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_one_bad_task_setting_keeps_the_others(tmp_path, monkeypatch):
    import json

    from autorun import task_lifecycle

    path = tmp_path / "task-lifecycle.config.json"
    path.write_text(json.dumps({"enabled": False, "task_pause_default_ttl_seconds": 0}), encoding="utf-8")
    monkeypatch.setattr(task_lifecycle, "CONFIG_PATH", path)

    config = task_lifecycle.TaskLifecycleConfig.load()
    assert config.enabled is False
    assert config.task_pause_default_ttl_seconds == task_lifecycle.TASK_PAUSE_DEFAULT_TTL_SECONDS


def test_a_rejected_cache_ok_leaves_the_prompt_held(monkeypatch):
    from autorun import cache_guard

    monkeypatch.setattr(cache_guard.CacheGuard, "take_held_prompt", lambda *_: pytest.fail("the held prompt was taken"))
    reply = str(_backend_session("claude").dispatch("UserPromptSubmit", prompt="/ar:cache ok 0"))
    assert "ar:cache ok:" in reply and "held-prompt" not in reply
