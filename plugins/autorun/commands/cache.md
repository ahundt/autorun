---
description: Notify before a prompt cache expires, and warn or stop before a prompt re-sends an expired one; optional tool-time cache thresholds
argument-hint: "[on|warn|off|set|ok|no|status] [args…]"
---

# Prompt cache guard (/ar:cache)

$ARGUMENTS

When this message's hook context holds a `<held-prompt>`, answer that
prompt as the user's message for this turn; this command needs no reply.

## What you see

Autorun holds prompts by default in the Claude Code terminal, the Claude
desktop app, T3 Code, and the Pi and Prime Agent terminal UI when they would
re-write an expired cache of 200,000 tokens or more. Prompts T3 Code marks as
sent by another agent or a scheduled task (`[T3 Code: ...`) are never held,
and neither are Pi prompts sent over RPC or by an extension. Other SDK hosts,
unknown entrypoints and other harnesses only warn by default when cache data
is available; `/ar:cache on` makes them hold where the cache lifetime is known
(see [Where it applies](#where-it-applies)).

Example hold in Claude Code:

```
autorun cost saver held this prompt: 257k-token context, 1 h cache expired 4 h 48 m ago (threshold 200k); resending pays for all 257k at cache-write price. Send again to proceed, or /clear to save (resume later: claude --resume <session-id>).

Also proceeds once:
  /ar:cache ok
Cut the cost:
  /clear
Or start a new session or combine requests into one prompt.
Stop the check in this session (prompt caching stays on):
  /ar:cache off
Turn off the global default (session settings still win):
  /ar:cache global off
Warn without holding:
  /ar:cache warn
Check only larger contexts:
  /ar:cache set expired-min-tokens 400k
```

Commands appear in the active harness's spelling. Nothing is added to the
model's context.

The cache has expired when the time since the last response is longer than
the cache lifetime that response wrote: 1 hour or 5 minutes on Claude Code,
read from the transcript. The context size is the input, cache-read and
cache-write tokens of that response. Each response that reads the cache
restarts the lifetime, so the clock runs from the last response, and an
unanswered prompt does not restart it.

When the record states no lifetime, autorun uses your `/ar:cache set age
<duration>`, else 300 seconds (CONFIG `cache_guard_default_lifetime_seconds`;
0 turns the guess off). 300 seconds is the shortest documented default:
Anthropic's [5-minute prompt cache](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
and OpenAI's [in-memory retention](https://developers.openai.com/api/docs/guides/prompt-caching)
of "around 5 to 10 minutes of inactivity". Google documents [no implicit-cache
lifetime](https://aistudio.google.com/docs/caching). Claude Code requests the
1-hour lifetime only for the main conversation on a subscription
([Claude Code docs](https://code.claude.com/docs/en/prompt-caching)); with an
API key, a cloud provider or usage credits it is 5 minutes. This
5-minute guess only warns. The longer guesses for OpenAI-backed records and
Gemini CLI (below) can hold, but only after twice the guessed time. The message
says what it assumed.
Anthropic measures the lifetime from the start of the request; autorun
measures from the last response. The check needs a record that reports
at least one cache-read or cache-write token.
Auto-compaction runs inside a turn that began with a prompt, so this check
runs before it, and an automatic compaction is never held. A manual `/compact`
on an expired cache is held like a prompt, because summarizing re-sends the
whole old context: run the same `/compact` again to proceed once, or `/clear`
to drop the context instead. Where the check only warns, `/compact` is not
checked, since a compaction hook has no way to show a notice. After a
compaction the next prompt is not checked for the context it replaced; the
check resumes with the next response.

In `autorun.config.json`, `cache_guard_expired_prompt_action` sets the
default for sessions with no setting of their own: `block` (the default),
`warn` or `off`. Any other value is logged and treated as `block`.

## Before it expires

Compacting while the cache is alive reads the old context at the cache-read
price. After it expires, compacting pays for all of it again. So about 10
minutes before the cache of an idle session expires, autorun shows a desktop
notification:

```
Prompt cache expires in about 9 min
my-project (claude, 257k tokens): run /compact now to avoid re-sending it all. Stop these: /ar:cache set notify-before off
```

You run `/compact` (`/compress` in Gemini CLI and Qwen Code) yourself;
autorun does not start it. Each response gets at most one notification, and
autorun checks once a minute, so a changed setting counts from the next check.
A session gets one only when all of these hold:

1. You have typed in it since the daemon started, it is still open, and it is
   waiting for you.
2. Its context is at or above the same 200,000-token floor as the hold.
3. Its cache lasts longer than the notice time, so a 5-minute cache gets none
   at the default 10 minutes.
4. `/ar:cache off` is not in force. `warn` keeps the notification.

```
/ar:cache set notify-before 20m          # earlier, in this session
/ar:cache set notify-before off          # none in this session
/ar:cache global set notify-before off   # none in sessions without their own setting
```

`cache_guard_notify_before_expiry_seconds` in `autorun.config.json` sets the
default (600; 0 for none). macOS uses `osascript`, and the first one may need
permission in System Settings, Notifications (listed as Script Editor). Linux
needs `notify-send`. Windows shows none. Where the record states no cache
lifetime, autorun uses your `/ar:cache set age <duration>`, else the lifetime
assumed for that harness (see [Where it applies](#where-it-applies)). A harness that runs
its hooks from a process that exits with them looks closed, so it gets none.

## What proceeding costs

Sending re-writes the whole context into the cache at the cache-write price
instead of reading it at the much lower cache-read price. On a 250,000-token
context that is one full-price write of 250,000 tokens. A new session or,
on Claude Code, `/clear` avoids re-writing the old context. Claude Code's
`/compact` shrinks later turns.

## Switching it

```
/ar:cache on      # hold in this session, including SDK hosts that can hold prompts
/ar:cache warn    # warn: show the message, send the prompt
/ar:cache off     # stop autorun's cache checks (prompt and tool-time) in this session; prompt caching stays on
```

Each takes an optional duration (`5m`, `1h`, or `perm`). A timed setting
returns to the previous setting when it ends. `/ar:cache global off` (or
`on`, `warn`) sets the default for sessions without their own setting.

Send the same text again to proceed once, or run `/ar:cache ok`. On Claude
Code every slash command is itself a model request, so `/ar:cache ok` sends
the held prompt in its place: one request answers it, as a resend would. A
held prompt over 9,000 characters is not sent that way; resend it. With
nothing held, `/ar:cache ok` lets the next prompt through. `/ar:cache ok 3`
also keeps passes for the next three prompts.

The check skips registered autorun commands, subagent hooks, prompts marked
as non-user, and Claude Code's three known wrappers: `<task-notification>`,
`<agent-message …>`, and `<cross-session-message …>`.

```
/ar:cache set expired-min-tokens 400k   # check only contexts of 400,000 tokens or more; 0 checks every size
/ar:cache                               # status: the prompt check's setting, the floor, thresholds, overrides
```

Token units: `50000`, `50,000`, `50_000`, `50k`, `.5M`. Durations: `5s`, `5m`,
`1h`, `2h30m`, `2d`, `perm`.

## Where it applies

| Harness | Cache data in its session records | Result |
| --- | --- | --- |
| Claude Code | yes, with the lifetime written | terminal, desktop app and T3 Code hold by default; other entrypoints warn unless you opt in with `/ar:cache on` |
| Codex | yes, in the rollout's `token_count` events, with no lifetime | warns, assuming 1 hour (Codex is OpenAI-backed); a compaction clears the reading until the next response. Hook input does not say whether a person typed the prompt (T3 Code's delegated Codex threads send agent-written prompts), so it holds only after `/ar:cache on`, and then only after 2 idle hours |
| Pi, Prime Agent below 0.10.0 | yes, with no lifetime | uses the lifetime you set with `/ar cache set age <duration>`, else an assumed 1 hour when an OpenAI backend answered (`message.api`, else `message.provider`, contains "openai", ignoring case; CONFIG `cache_guard_openai_assumed_lifetime_seconds`) or 5 minutes otherwise (see above). A prompt typed in the terminal UI is checked from Pi's `input` event and held like Claude Code's (a set age, or past twice the assumed lifetime); the text goes back in the editor, so Enter resends it. Print mode (`pi -p`) warns unless you opt in with `/ar cache global on` or `cache_guard_expired_prompt_action` set to `block` in the config file, and then holds only under the same lifetime rule; RPC and extension prompts and messages queued during a turn are not checked |
| Gemini CLI, Qwen Code | yes, with no lifetime: Gemini 0.51 `chats/session-*.jsonl` (`type: "gemini"` messages with `tokens.input`/`tokens.cached`, also inside `$set` rewrites) and older `.json` sessions; Qwen `chats/<session>.jsonl` assistant records with `usageMetadata` (read from its source; no local Qwen transcript was available to check) | warns using the lifetime you set with `/ar:cache set age <duration>`, else an assumed 30 minutes for Gemini CLI (it documents no fixed lifetime; measured: 72% of requests still read the cache after 5-10 idle minutes, 15% after 30-60) and 5 minutes for Qwen Code. Holds only after `/ar:cache on`: with an age you set, or on Gemini CLI also past twice the assumed 30 minutes |
| Antigravity | yes, with no lifetime: `PLANNER_RESPONSE` rows in the `transcriptPath` JSONL carry `input_tokens` and `cache_read_tokens` | warns on the first model call of a turn using the lifetime rule above (5 minutes unless you set an age). Holds only after `/ar:cache on` and `/ar:cache set age <duration>`; a held turn ends with an error message before the model is called |
| OpenCode | yes, with no lifetime: the plugin reads the newest response's tokens through OpenCode's SDK (`client.session.messages`) and sends them with the prompt | warns using the lifetime you set, else an assumed 1 hour for an OpenAI provider (`providerID` contains "openai") or 5 minutes otherwise. Holds only after `/ar-cache on`: with an age you set, or past twice the assumed hour for an OpenAI provider. A notice gives the reason and your text goes back in the input, so Enter resends it; if the prompt had an attachment, press the up arrow instead. Outside the terminal UI (`opencode run`), a held prompt fails with "Unexpected server error" and no reason |
| ForgeCode | sends autorun no events | not applicable |

A response that arrives after the lifetime while a turn is already running
(a slow tool result) is not caught: the turn has started.

## Tool-time thresholds (optional)

After `/ar:cache on` or `warn`, these also run before each tool call and deny
it when one trips. None is set by default.

```
/ar:cache set ratio 0.3    # deny when cache_read / (input + cache read + cache write) < 30%
/ar:cache set read 50k     # deny when cache-read tokens < 50,000
/ar:cache set age 10m      # deny when the last response is older than 10 minutes

/ar:cache ok 5m            # allow for 5 minutes
/ar:cache ok 3             # allow the next 3 tool uses (or the next 3 prompts)
/ar:cache ok perm          # allow until the session ends
/ar:cache no               # cancel outstanding ok grants
```

They never block a prompt; at prompt time only the expiry check runs. Missing
data never trips anything: no transcript, no usage record, or a record the
reader cannot parse means allow.

`autorun --cache-snapshot` is still accepted so an old statusline line keeps
working, but it does nothing. You can remove it from your statusline script.

Implementation: `plugins/autorun/src/autorun/cache_guard.py`
(`CacheGuard.check_prompt_after_expiry` at prompt time, `CacheGuard.check` at
tool time).
