#!/usr/bin/env python3
"""TDD for platform-correct response logic in core.py."""

import json
from pathlib import Path

import pytest

from autorun.core import EventContext, normalize_hook_payload, validate_hook_response


HARNESSES = ("claude", "gemini", "qwen", "antigravity", "codex")


def _dual_pretool_response(
    root_decision,
    permission_decision,
    event_name,
    *,
    include_root_permission=False,
    hide_duplicate_reason=False,
):
    """Build the frozen Claude/Gemini golden shape, independently of HookProtocol."""
    response = {
        "decision": root_decision,
        "reason": "" if hide_duplicate_reason else "Reason",
        "continue": True,
        "stopReason": "",
        "suppressOutput": False,
        "systemMessage": "" if hide_duplicate_reason else "Reason",
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "permissionDecision": permission_decision,
            "permissionDecisionReason": "Reason",
        },
    }
    if include_root_permission:
        response["permissionDecision"] = permission_decision
    return response


PRETOOL_WIRE_CASES = (
    (
        "claude",
        "allow",
        {
            **_dual_pretool_response("approve", "allow", "PreToolUse", include_root_permission=True),
            # Of an allow's fields, Claude itself reads only additionalContext.
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "permissionDecisionReason": "Reason",
                "additionalContext": "Reason",
            },
        },
    ),
    (
        "claude",
        "deny",
        _dual_pretool_response("block", "deny", "PreToolUse", include_root_permission=True, hide_duplicate_reason=True),
    ),
    ("claude", "ask", _dual_pretool_response("block", "ask", "PreToolUse", include_root_permission=True)),
    ("gemini", "allow", _dual_pretool_response("allow", "allow", "BeforeTool")),
    ("gemini", "deny", _dual_pretool_response("deny", "deny", "BeforeTool")),
    ("gemini", "ask", _dual_pretool_response("deny", "deny", "BeforeTool")),
    (
        "qwen",
        "allow",
        {
            "systemMessage": "Reason",
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "permissionDecisionReason": "Reason",
                "additionalContext": "Reason",
            },
        },
    ),
    (
        "qwen",
        "deny",
        {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "Reason"}},
    ),
    (
        "qwen",
        "ask",
        {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "Reason"}},
    ),
    ("antigravity", "allow", {"decision": "allow", "reason": "Reason"}),
    ("antigravity", "deny", {"decision": "deny", "reason": "Reason"}),
    ("antigravity", "ask", {"decision": "ask", "reason": "Reason"}),
    (
        "codex",
        "allow",
        {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "Reason"}},
    ),
    (
        # Root reason/systemMessage no longer duplicate
        # hookSpecificOutput.permissionDecisionReason. Codex's own parser
        # (codex-rs/hooks/src/engine/output_parser.rs parse_pre_tool_use)
        # ignores root reason entirely once hookSpecificOutput carries a
        # permissionDecision, so dropping the root/systemMessage copies here
        # does not change what Codex's agent loop reads — it only removes
        # the duplicate "warning"/"feedback" rows Codex's TUI used to render
        # for the identical text.
        "codex",
        "deny",
        {
            "decision": "block",
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "Reason",
            },
        },
    ),
    (
        "codex",
        "ask",
        {
            "decision": "block",
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "Reason",
            },
        },
    ),
)


class TestDualPlatformResponse:
    """Verify that respond() logic returns platform-correct JSON."""

    def test_stop_injection_claude(self):
        """Claude Stop event should use decision='block' and continue=True."""
        ctx = EventContext("test", "Stop", cli_type="claude")
        resp = ctx.respond("block", "Keep working")
        assert resp["decision"] == "block"
        assert resp["continue"] is True
        # reason (not systemMessage) carries the continuation
        # guidance — Claude Code independently renders systemMessage as its
        # own "<hook> says: <text>" row AND the block reason as a
        # "<hook> hook error: <text>" row, so setting both duplicates text
        # on two UI surfaces.
        assert resp["reason"] == "Keep working"
        assert "systemMessage" not in resp

    def test_stop_block_does_not_duplicate_system_message(self):
        """Regression test: Stop/SubagentStop block responses must not
        set systemMessage alongside decision+reason for claude/gemini —
        Claude Code's client renders each as its own duplicate UI row."""
        for cli_type in ("claude", "gemini"):
            for event in ("Stop", "SubagentStop"):
                resp = EventContext("bug-f", event, cli_type=cli_type).respond("block", "Reason")
                assert resp["decision"] in ("block", "deny")
                assert resp["reason"] == "Reason"
                assert "systemMessage" not in resp, (cli_type, event, resp)

    @pytest.mark.parametrize("event", ["Stop", "SubagentStop"])
    def test_claude_stop_schema_preserves_documented_additional_context(self, event):
        response = {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": "Run the test suite before finishing",
            }
        }

        assert validate_hook_response(event, response, cli_type="claude") == response

    def test_stop_injection_gemini(self):
        """Gemini Stop event should use decision='deny' and continue=True."""
        ctx = EventContext("test", "Stop", cli_type="gemini")
        resp = ctx.respond("block", "Keep working")
        # CRITICAL: For Gemini, AfterAgent (Stop) needs 'deny' to trigger turn retry
        assert resp["decision"] == "deny"
        assert resp["continue"] is True
        assert resp["reason"] == "Keep working"

    def test_pretooluse_deny_claude(self):
        """Claude PreToolUse deny should return block/deny schema."""
        ctx = EventContext("test", "PreToolUse", cli_type="claude")
        resp = ctx.respond("deny", "Blocked")
        assert resp["decision"] == "block"
        assert resp["permissionDecision"] == "deny"
        assert resp["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_pretooluse_deny_gemini(self):
        """Gemini PreToolUse deny should return simple decision='deny'."""
        ctx = EventContext("test", "PreToolUse", cli_type="gemini")
        resp = ctx.respond("deny", "Blocked")
        assert resp["decision"] == "deny"
        # We now include hookSpecificOutput for universal test compatibility
        assert "hookSpecificOutput" in resp
        assert resp["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_ask_mapping_gemini(self):
        """Gemini doesn't support 'ask', should map to 'deny'."""
        ctx = EventContext("test", "PreToolUse", cli_type="gemini")
        resp = ctx.respond("ask", "Are you sure?")
        assert resp["decision"] == "deny"

    def test_qwen_uses_native_events_and_preserves_ask(self):
        ctx = EventContext("test", "PreToolUse", cli_type="qwen")
        resp = ctx.respond("ask", "Confirm this tool")
        assert resp["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
        assert resp["hookSpecificOutput"]["permissionDecision"] == "ask"

    def test_qwen_stop_blocks_stop_without_duplicate_message_channel(self):
        ctx = EventContext("test", "Stop", cli_type="qwen")
        assert ctx.respond("block", "Keep working") == {"decision": "block", "reason": "Keep working"}

    def test_antigravity_pretool_and_stop_use_native_contract(self):
        tool = EventContext("test", "PreToolUse", cli_type="antigravity")
        assert tool.respond("deny", "Blocked") == {"decision": "deny", "reason": "Blocked"}
        stop = EventContext("test", "Stop", cli_type="antigravity")
        assert stop.respond("block", "Keep working") == {"decision": "continue", "reason": "Keep working"}

    def test_antigravity_allowed_stop_notice_queue_failure_logs_and_stays_allowed(
        self, monkeypatch, caplog
    ):
        stop = EventContext("agy-stop-notice-failure", "Stop", cli_type="antigravity")

        def fail(_message):
            raise RuntimeError("state unavailable")

        monkeypatch.setattr(EventContext, "queue_deferred_stop_notice", lambda self, message: fail(message))
        with caplog.at_level("ERROR", logger="autorun.core"):
            response = stop.respond("allow", "Waiting on you: approve publishing.")

        assert response == {"decision": ""}
        assert "could not queue an allowed Stop notice" in caplog.text
        assert "state unavailable" in caplog.text

    def test_antigravity_allowed_stop_notice_is_delivered_once_at_preinvocation(self):
        from autorun.plugins import app

        session_id = "agy-deferred-stop-notice"
        stop = EventContext(session_id, "Stop", cli_type="antigravity")
        assert stop.respond("allow", "Waiting on you: approve publishing.") == {"decision": ""}

        first = app.dispatch(EventContext(session_id, "BeforeModel", cli_type="antigravity"))
        second = app.dispatch(EventContext(session_id, "BeforeModel", cli_type="antigravity"))

        assert first == {"injectSteps": [{"ephemeralMessage": "Waiting on you: approve publishing."}]}
        assert second is None, "the queued notice must be consumed exactly once"

    def test_antigravity_tool_result_text_reaches_the_next_model_call(self):
        """PostToolUse there can only replace the tool's output, so autorun never uses it."""
        from autorun.plugins import app

        session_id = "agy-tool-result-text"
        after = EventContext(session_id, "PostToolUse", cli_type="antigravity")
        after.add_chain_notification("reminder", channel="both")
        assert after.respond("allow", "") == {}
        assert EventContext(session_id, "PostToolUse", cli_type="antigravity").respond("allow", "") == {}

        first = app.dispatch(EventContext(session_id, "BeforeModel", cli_type="antigravity"))
        assert first == {"injectSteps": [{"ephemeralMessage": "reminder"}]}
        assert app.dispatch(EventContext(session_id, "BeforeModel", cli_type="antigravity")) is None

    def test_codex_stop_uses_one_continuation_channel(self):
        ctx = EventContext("test", "Stop", cli_type="codex")
        assert ctx.respond("block", "Keep working") == {"decision": "block", "reason": "Keep working"}

    def test_ask_capability_matrix_is_platform_native(self):
        claude = EventContext("test", "PreToolUse", cli_type="claude").respond("ask", "Why")
        gemini = EventContext("test", "PreToolUse", cli_type="gemini").respond("ask", "Why")
        qwen = EventContext("test", "PreToolUse", cli_type="qwen").respond("ask", "Why")
        agy = EventContext("test", "PreToolUse", cli_type="antigravity").respond("ask", "Why")
        codex = EventContext("test", "PreToolUse", cli_type="codex").respond("ask", "Why")

        assert claude["hookSpecificOutput"]["permissionDecision"] == "ask"
        assert gemini["decision"] == "deny"
        assert gemini["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert qwen == {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": "Why",
            }
        }
        assert agy == {"decision": "ask", "reason": "Why"}
        assert codex["decision"] == "block"

    @pytest.mark.parametrize(
        ("cli_type", "event", "expected"),
        [
            (
                "claude",
                "UserPromptSubmit",
                {
                    "decision": "block",
                    "reason": "Blocked",
                    "continue": True,
                    "stopReason": "",
                    "suppressOutput": False,
                    "systemMessage": "Blocked",
                },
            ),
            (
                "claude",
                "PostToolUse",
                {
                    "continue": True,
                    "stopReason": "",
                    "suppressOutput": False,
                    "systemMessage": "Blocked",
                    "decision": "approve",
                    "reason": "",
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": "Blocked",
                    },
                },
            ),
            (
                "gemini",
                "UserPromptSubmit",
                {
                    "continue": True,
                    "stopReason": "",
                    "suppressOutput": False,
                    "systemMessage": "Blocked",
                    "decision": "deny",
                    "reason": "Blocked",
                },
            ),
            (
                "gemini",
                "PostToolUse",
                {
                    "continue": True,
                    "stopReason": "",
                    "suppressOutput": False,
                    "systemMessage": "Blocked",
                    "hookSpecificOutput": {
                        "hookEventName": "AfterTool",
                        "additionalContext": "Blocked",
                    },
                },
            ),
            (
                "qwen",
                "UserPromptSubmit",
                {
                    "continue": True,
                    "stopReason": "",
                    "suppressOutput": False,
                    "systemMessage": "Blocked",
                    "decision": "deny",
                    "reason": "Blocked",
                },
            ),
            (
                "qwen",
                "PostToolUse",
                {
                    "continue": True,
                    "stopReason": "",
                    "suppressOutput": False,
                    "systemMessage": "Blocked",
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": "Blocked",
                    },
                },
            ),
            (
                "antigravity",
                "BeforeModel",
                {
                    "injectSteps": [{"ephemeralMessage": "Blocked"}],
                },
            ),
            (
                "antigravity",
                "PostToolUse",
                {},
            ),
            (
                "codex",
                "UserPromptSubmit",
                {
                    "continue": True,
                    "stopReason": "",
                    "suppressOutput": False,
                    "systemMessage": "Blocked",
                    "decision": "block",
                    "reason": "Blocked",
                },
            ),
            (
                "codex",
                "PostToolUse",
                {
                    "continue": True,
                    "stopReason": "",
                    "systemMessage": "Blocked",
                    "decision": "block",
                    "reason": "Blocked",
                },
            ),
        ],
    )
    def test_context_deny_wire_contract_regressions(self, cli_type, event, expected):
        """Pin compatibility-sensitive context outputs, including Agy feedback."""
        response = EventContext("context-matrix", event, cli_type=cli_type).respond("deny", "Blocked")
        assert response == expected

    @pytest.mark.parametrize(("cli_type", "decision", "expected"), PRETOOL_WIRE_CASES)
    def test_pretool_decision_matrix_exact(self, cli_type, decision, expected):
        """Pin every native PreTool shape; no extra field may silently leak."""
        response = EventContext("pretool-matrix", "PreToolUse", cli_type=cli_type).respond(decision, "Reason")
        assert response == expected
        assert response.get("continue") is not False

    @pytest.mark.parametrize(
        ("cli_type", "expected"),
        [
            # claude/gemini no longer set systemMessage here —
            # it duplicated the block reason as a second, independently
            # rendered UI row (see test_bug_f_stop_block_does_not_duplicate_
            # system_message above).
            ("claude", {"continue": True, "decision": "block", "reason": "Reason", "stopReason": "", "suppressOutput": False}),
            ("gemini", {"continue": True, "decision": "deny", "reason": "Reason", "stopReason": "", "suppressOutput": False}),
            ("qwen", {"decision": "block", "reason": "Reason"}),
            ("antigravity", {"decision": "continue", "reason": "Reason"}),
            ("codex", {"decision": "block", "reason": "Reason"}),
        ],
    )
    def test_stop_block_matrix_exact(self, cli_type, expected):
        assert EventContext("stop-matrix", "Stop", cli_type=cli_type).respond("block", "Reason") == expected

    @pytest.mark.parametrize(
        ("cli_type", "expected"),
        [
            # Same systemMessage removal as test_stop_block_matrix_exact above.
            ("claude", {"continue": True, "decision": "block", "reason": "Reason", "stopReason": "", "suppressOutput": False}),
            ("gemini", {"continue": True, "decision": "deny", "reason": "Reason", "stopReason": "", "suppressOutput": False}),
            ("qwen", {"decision": "block", "reason": "Reason"}),
            ("antigravity", {"decision": "continue", "reason": "Reason"}),
            ("codex", {"decision": "block", "reason": "Reason"}),
        ],
    )
    def test_subagent_stop_block_matrix_exact(self, cli_type, expected):
        assert EventContext("subagent-stop-matrix", "SubagentStop", cli_type=cli_type).respond("block", "Reason") == expected

    @pytest.mark.parametrize("cli_type", HARNESSES)
    def test_stop_allow_never_blocks_or_stops_agent(self, cli_type):
        response = EventContext("stop-allow", "Stop", cli_type=cli_type).respond("allow", "Reason")
        if cli_type == "antigravity":
            assert response == {"decision": ""}
        else:
            assert response == {
                "continue": True,
                "stopReason": "",
                "suppressOutput": False,
                "systemMessage": "Reason",
            }

    def test_qwen_allowed_stop_notice_uses_pinned_system_message_contract(self):
        fixture = json.loads(
            (Path(__file__).parent / "fixtures/hook_contracts/qwen-0.21.15-stop-output.json").read_text()
        )
        assert fixture["version"] == "0.21.15"
        assert fixture["allowed_stop_notice_field"] == "systemMessage"
        assert "systemMessage" in fixture["stop_output_fields"]

        response = EventContext("qwen-stop-notice", "Stop", cli_type="qwen").respond(
            "allow", "Waiting on you: approve publishing the release."
        )
        assert response == {
            "continue": True,
            "stopReason": "",
            "suppressOutput": False,
            "systemMessage": "Waiting on you: approve publishing the release.",
        }

    @pytest.mark.parametrize("cli_type", HARNESSES)
    def test_session_start_matrix_exact(self, cli_type):
        response = EventContext(
            "start-matrix", "SessionStart", cli_type=cli_type
        ).respond("allow", "Reason")
        if cli_type == "antigravity":
            fixture = json.loads(
                (Path(__file__).parent / "fixtures/hook_contracts/antigravity-1.1.12-hook-output.json").read_text()
            )
            assert fixture["version"] == "1.1.12"
            assert fixture["session_start_output_fields"] == ["injectSteps"]
            assert response == {"injectSteps": [{"ephemeralMessage": "Reason"}]}
            return
        # systemMessage is for the user, additionalContext for the model. Codex
        # shows the user both fields, so it gets the text once.
        assert response == {
            "continue": True,
            "stopReason": "",
            "suppressOutput": False,
            "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "Reason"},
            **({} if cli_type == "codex" else {"systemMessage": "Reason"}),
        }

    @pytest.mark.parametrize("cli_type", ("claude", "gemini", "qwen"))
    def test_context_channel_routing_preserves_pre_protocol_semantics(self, cli_type):
        response = EventContext("channel-matrix", "UserPromptSubmit", cli_type=cli_type).respond("allow", "Reason", to_human=False, to_ai="AI only")
        assert response.get("systemMessage") == "AI only"
        assert response.get("reason") == "Reason"
        assert response["hookSpecificOutput"]["additionalContext"] == "AI only"
        assert response.get("continue") is not False

    def test_codex_empty_context_channels_emit_no_payload(self):
        response = EventContext("codex-empty-context", "UserPromptSubmit", cli_type="codex").respond("allow", "", to_human=False, to_ai=False)
        assert response == {}


def test_normalize_antigravity_first_preinvocation_as_user_prompt():
    first = normalize_hook_payload({
        "cli_type": "antigravity",
        "hook_event_name": "PreInvocation",
        "conversationId": "agy-prompt",
        "invocationNum": 0,
        "lastUserInput": "Fix the failing unit test",
    })
    later = normalize_hook_payload({
        "cli_type": "antigravity",
        "hook_event_name": "PreInvocation",
        "conversationId": "agy-prompt",
        "invocationNum": 1,
        "lastUserInput": "Fix the failing unit test",
    })

    assert first["hook_event_name"] == "UserPromptSubmit"
    assert first["prompt"] == "Fix the failing unit test"
    assert later["hook_event_name"] == "BeforeModel"


@pytest.mark.parametrize(
    ("cli_type", "external", "internal"),
    [
        ("gemini", "BeforeTool", "PreToolUse"),
        ("qwen", "PreToolUse", "PreToolUse"),
        ("antigravity", "PreInvocation", "BeforeModel"),
        ("antigravity", "PostInvocation", "AfterModel"),
        ("codex", "Stop", "Stop"),
    ],
)
def test_payload_normalization_uses_selected_protocol(cli_type, external, internal):
    normalized = normalize_hook_payload(
        {
            "cli_type": cli_type,
            "hook_event_name": external,
            "session_id": "protocol-test",
        }
    )
    assert normalized["cli_type"] == cli_type
    assert normalized["hook_event_name"] == internal


def test_claude_stop_payload_preserves_current_structured_fields():
    background_tasks = [{"id": "task-1", "status": "running", "description": "Run tests"}]
    session_crons = [{"id": "cron-1", "schedule": "*/5 * * * *"}]
    normalized = normalize_hook_payload(
        {
            "cli_type": "claude",
            "hook_event_name": "Stop",
            "session_id": "structured-stop",
            "stop_hook_active": True,
            "last_assistant_message": "I am still running the tests.",
            "background_tasks": background_tasks,
            "session_crons": session_crons,
        }
    )

    assert normalized["stop_hook_active"] is True
    assert normalized["last_assistant_message"] == "I am still running the tests."
    assert normalized["background_tasks"] == background_tasks
    assert normalized["session_crons"] == session_crons


def test_event_context_exposes_structured_stop_fields_without_mutation():
    background_tasks = [{"id": "task-1", "status": "running"}]
    session_crons = [{"id": "cron-1"}]
    ctx = EventContext(
        "structured-stop",
        "Stop",
        stop_hook_active=True,
        last_assistant_message="Still working.",
        background_tasks=background_tasks,
        session_crons=session_crons,
    )

    assert ctx.stop_hook_active is True
    assert ctx.last_assistant_message == "Still working."
    assert ctx.background_tasks == tuple(background_tasks)
    assert ctx.session_crons == tuple(session_crons)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


@pytest.mark.parametrize(
    "event", ["PreToolUse", "PostToolUse", "UserPromptSubmit", "BeforeModel", "AfterModel", "Stop", "SubagentStop"]
)
def test_antigravity_filtering_an_already_native_response_changes_nothing(event):
    """The daemon filters a response to Antigravity's schema and the `autorun`
    client filters it again on the way out. The second pass found no Claude
    message field in {"injectSteps": [...]} and returned {}, so a wheel
    install's `/ar` command output never reached Antigravity."""
    from autorun.core import validate_hook_response

    claude_shaped = {
        "continue": True,
        "stopReason": "",
        "suppressOutput": False,
        "systemMessage": "autorun says hello",
        "decision": "block",
        "reason": "autorun says hello",
    }
    once = validate_hook_response(event, claude_shaped, "antigravity")
    assert validate_hook_response(event, once, "antigravity") == once
