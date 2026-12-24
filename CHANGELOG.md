# Changelog

Notable changes to the autorun marketplace (`ar`, `autorun-skills`, and
`pdf-extractor`).

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions are the plugin versions in `.claude-plugin/marketplace.json`; the
marketplace itself carries a separate `version` field.

## [1.0.0rc7] - 2026-12-24

The git commit reminder, which printed on nearly every git command, now shows on
a session's first git command, on every 50th after that, and again after a
compaction. `/ar:git-commit-reminder off` stops it. `/ar:cache on` can now hold a
prompt (stop it until you send it again) in Gemini CLI, Qwen Code, Antigravity and
OpenCode, which could only warn when a prompt would re-send an expired cache.
Warnings and task reminders that some coding CLIs dropped now reach the model,
and the `/ar:cache` cost warning goes only to you. A desktop notification tells
you to compact a large idle session shortly before its prompt cache expires.

### Upgrading from 1.0.0rc6

These apply whichever way you upgrade:

1. If you turned holding on, with `/ar:cache on`, `/ar:cache global on`, or
   `"cache_guard_expired_prompt_action": "block"` in
   `~/.autorun/autorun.config.json`, then Gemini CLI, Qwen Code, Antigravity and
   OpenCode can now hold a prompt (Changed item 2). To get only warnings in a
   session, run `/ar:cache warn` there.
2. If you have a rule file (`.claude/autorun.*.local.md`, read in every CLI) for
   a command that has a built-in warning, such as `git`, the file now takes
   effect. With `action: block`, which is also what a file without an `action`
   means, autorun starts blocking those commands. Edit or delete the file if you
   do not want that.
3. The repeat limit on warnings now counts matching commands instead of seconds,
   and seconds cannot be converted to a count, so the old setting names do
   nothing. A rule file with `dedup_category: integration_warning` keeps working
   and repeats its warning on every 50th match. To choose another count, set one
   of these. `1` shows every match. `0` now never shows the warning; as a number
   of seconds it showed every one.

   | Where | Old name, ignored | New name |
   | --- | --- | --- |
   | `~/.autorun/autorun.config.json` | `message_dedup_window_seconds` | `message_dedup_repeat_every_matches` |
   | rule file | `dedup_window_seconds` | `dedup_repeat_every_matches` |

4. Claude Code may now ask for permission before git commands that it used to
   run without asking (Changed item 5). To let them run, add a rule such as
   `Bash(git commit:*)` with Claude Code's `/permissions`.

### Added

1. `/ar:git-commit-reminder` controls the git commit reminder from the prompt:
   `off` stops it, `on` turns it back on, and a count such as `200` shows it
   every 200 git commands. Each applies to the current session.
   `/ar:git-commit-reminder --global off` applies to it and to every session
   without its own setting. The reminder itself now names the command. The model
   cannot run it, and it does not change which git commands are blocked.
2. About 10 minutes before the prompt cache of an idle session with 200,000
   tokens or more expires, a desktop notification on macOS, or on Linux with
   `notify-send`, tells you to run `/compact` (`/compress` in Gemini CLI and
   Qwen Code) while that is still cheap. autorun does not compact for you.
   `/ar:cache set notify-before 20m` changes the time and
   `/ar:cache set notify-before off` stops it, in that session;
   `/ar:cache global set notify-before off` covers every session without its own
   setting. A cache that lasts no longer than the notice time, such as a
   5-minute one by default, gets no notification. Details:
   [cache.md, Before it expires](https://github.com/ahundt/autorun/blob/main/plugins/autorun/commands/cache.md#before-it-expires).

### Changed

1. The git commit reminder shows on the first git command of a session, on every
   50th after that, and again on the first git command after a compaction. In
   1.0.0rc6 it was skipped only within 3 seconds of the last copy. Its text now
   starts "Git commit reminder" instead of "Git commit rules".
2. With holding turned on (`/ar:cache on`, `/ar:cache global on`, or the config
   file), Gemini CLI, Qwen Code, Antigravity and OpenCode hold a prompt that
   would re-send an expired cache of 200,000 tokens or more (the default
   minimum). With holding off, the default there, they still only warn. To send
   a held prompt, send the same text again. OpenCode's terminal UI puts it back
   in the input for you, unless it had an attachment; `opencode run` only
   reports "Unexpected server error". None of the four records how long its
   cache lasts, so set it, for example with `/ar:cache set age 1h`. If you do
   not, Gemini CLI holds after 1 idle hour and OpenCode after 2 idle hours on
   OpenAI models, while Qwen Code, Antigravity, and OpenCode on other models
   only warn. Details:
   [cache.md, Where it applies](https://github.com/ahundt/autorun/blob/main/plugins/autorun/commands/cache.md#where-it-applies).
3. A rule file for a command that has a built-in warning now replaces that
   warning, as the README said it did. A rule file that blocks can replace the
   text of a built-in block, but no rule file can turn a built-in block into a
   warning.
4. `/ar:reload` also rereads `~/.autorun/autorun.config.json`, which used to
   need `/ar:restart-daemon`. Settings the daemon reads only when it starts
   still need that restart, such as timeouts, the storage backend, and memory
   and log limits. The model can no longer run `/ar:reload`, because the file
   can loosen autorun's safety guards.
5. In Claude Code, a warning from autorun no longer approves the tool call. The
   git commit reminder, a task reminder, and the notice that autorun is not
   working fully each made Claude Code skip its own permission prompt, for
   example for `git commit`. Claude Code now asks wherever your permission mode
   and rules say it should. An `/ar:ok` grant still approves the command you
   name.

### Fixed

1. A rule file (`.claude/autorun.*.local.md`) with a value of the wrong type,
   such as `pattern: [curl, wget]` where `patterns:` was meant, turned off every
   built-in block in that project, including those on `rm` and
   `git push --force`. `pattern` and `patterns` now each accept one pattern or a
   list, and autorun skips a file it cannot read and keeps the built-in blocks.
2. The model did not see autorun's warnings on tool calls that went ahead. In
   Claude Code only you saw them, and Qwen Code, Pi, Prime Agent and OpenCode
   showed them to no one. The model now gets them in all five, which uses
   tokens, and Qwen Code and OpenCode show them to you too. A warning from your
   own rule file is sent on every match unless the file sets
   `dedup_category: integration_warning`, which limits it to every 50th match.
3. When a session resumed or was compacted in Claude Code, Codex, Gemini CLI or
   Qwen Code, only you saw the list of unfinished tasks. The model now gets it
   too.
4. OpenCode and Antigravity dropped the text autorun adds after a tool call, such
   as a task reminder. The model now gets it: with the tool's result in OpenCode,
   and before the next model call in Antigravity.
5. Pi, Prime Agent, OpenCode and Antigravity put the `/ar:cache` cost warning in
   the model's context. Now only you see it.
6. `/ar:cache ok` sends the held prompt. A mistyped command such as
   `/ar:cache ok 0` sent it too. Now it reports the error and the prompt stays
   held.
7. Setting one `/ar:cache` threshold in a session copied the global ones into
   that session, so later global changes had no effect there. Now it stores only
   the one you set. A session that already has the copies keeps them.
8. Each time autorun blocked a git command or printed an `Allowed 'git push'`
   notice, it repeated the git commit reminder. It no longer does.
9. When autorun recovered a plan at session start, the list of unfinished tasks
   was not shown. Both now appear.
10. When autorun keeps the agent working because tasks are unfinished, the task
    list it repeats could name tasks finished since the first copy. It now lists
    only unfinished ones.
11. An invalid `task_pause_default_ttl_seconds`, such as `0`, in
    `~/.autorun/task-lifecycle.config.json` reset every setting in the file,
    which turned task tracking back on for someone who had set
    `"enabled": false`. Now only that setting falls back to its default.
12. OpenCode did not show autorun's notice when it lets the agent stop with
    tasks unfinished, for example after blocking several stops in a row. Its
    terminal UI now does.
13. After a resume or a compaction, a task warning could read "0+ tool calls
    without a task update". It now says "your task list needs an update".

### For contributors

1. The OpenCode plugin sent the daemon `ar:[object Object]` at each start,
   because OpenCode calls every exported function as a plugin. `runArCommand`
   now ignores such a call.
2. A hold in OpenCode throws from `chat.message`. OpenCode 1.18.31 then shows
   "Unexpected server error", so the plugin sends the reason 400 ms later, which
   replaces that message.
3. Antigravity's `PostToolUse` hook can only overwrite a tool's result, and not
   every release passes the hook that result. autorun queues the task reminder or
   other text and adds
   it through `injectSteps` at the next `PreInvocation`.

## [1.0.0rc6] - 2026-12-19

1.0.0rc6 changes `/ar:cache`, the check that catches a prompt sent after the
prompt cache expired. Such a prompt re-sends the whole conversation as new
input, which costs far more than a cached read, so autorun holds it (stops it
until you send it again) or warns (sends it and prints a notice). The default
minimum conversation size rises from 100,000 to 200,000 tokens. The hold's first
line now shows the cost and the next step. T3 Code's Claude sessions and Pi's
terminal UI can now hold instead of only warning. Codex, Gemini CLI, Antigravity
and OpenCode are checked for the first time, and warn.

### Upgrading from 1.0.0rc5

1. Quit and relaunch each coding CLI or app autorun is installed in, then start
   or resume a session: a running session keeps the hooks it loaded when it
   started. Config files, task state and `/ar:` commands carry over.
2. A conversation of 100,000 to 199,999 tokens no longer gets a hold or a
   warning by default. To keep the 1.0.0rc5 minimum in every session, run
   `/ar:cache global set expired-min-tokens 100k` once in any session. Without
   `global`, the command changes only the session it runs in. To set it in a
   file instead, add `"cache_guard_expired_min_tokens": 100000` to
   `~/.autorun/autorun.config.json` and run `autorun --restart-daemon`.
3. T3 Code's Claude sessions and Pi's terminal UI can now hold a prompt where
   1.0.0rc5 only warned (Changed items 3 and 6). To send a held prompt, send it
   again; in Pi, press Enter, because the text is back in the editor. To get
   warnings instead of holds, run `/ar:cache warn` (`/ar cache warn` in Pi) for
   one session, or `/ar:cache global warn` (`/ar cache global warn`) for every
   session without its own setting.

### Highlights

What `/ar:cache` does in each coding CLI. Type the command in the agent's
prompt, spelled as in the last column. Full rules: [cache.md, Where it
applies](https://github.com/ahundt/autorun/blob/main/plugins/autorun/commands/cache.md#where-it-applies).

| Where | 1.0.0rc5 | 1.0.0rc6 | Type |
| --- | --- | --- | --- |
| Claude Code terminal and desktop app | holds | holds | `/ar:cache` |
| T3 Code, Claude sessions | warns | holds (Changed item 3) | `/ar:cache` |
| Pi, Prime Agent before 0.10.0 | warns | terminal UI holds with a lifetime you set, or after 2 idle hours on OpenAI models; otherwise warns (Changed item 6) | `/ar cache` |
| Codex | not checked | warns; can hold if you opt in (Changed item 7) | `ar:cache` |
| Gemini CLI | not checked | warns (Changed item 8) | `/ar:cache` |
| Qwen Code | warns | warns, context size corrected (Changed item 8) | `/ar:cache` |
| Antigravity | not checked | warns (Changed item 9) | `/ar:cache` |
| OpenCode | not checked | warns (Changed item 10) | `ar:cache` |
| Prime Agent 0.10.0 and later | not checked | not checked: it has no hooks | none |

### Changed

1. The default minimum conversation size rises from 100,000 to 200,000 tokens;
   smaller conversations get neither a hold nor a warning. Over 8 weeks of the
   maintainer's Claude Code sessions, 200k would have held 11.5 expired-cache
   prompts a week instead of 19.8, 42% fewer. Expired-cache prompts of 20,000
   tokens and up that now go out without a hold cost 0.39% of the maintainer's
   weekly Claude Code usage at API rates, up from 0.03%. The "Check only larger
   contexts" line of a hold or warning suggests twice the current minimum, and
   at least 200k: 400k at the new default.
2. The hold's first line, which Claude Code prints right after "blocked by
   hook:", now carries the numbers and the next step:

   ```text
   autorun cost saver held this prompt: 257k-token context, 1 h cache expired 4 h 48 m ago (threshold 200k); resending pays for all 257k at cache-write price. Send again to proceed, or /clear to save (resume later: claude --resume <id>).
   ```

   In 1.0.0rc5 that line read "ar:cache held this prompt. The prompt cache
   expired 4 h 48 m ago, so sending it", and the rest followed on later lines. A
   held `/compact` says "Run /compact again to proceed". Outside Claude Code,
   the line ends "start a new session to save (session <id>)". A warning starts
   "autorun cost notice, prompt sent:". When the last response recorded no cache
   writes, "uncached" replaces "at cache-write price". The line does not show
   the model's context window size, because Claude Code's hook input and
   transcript do not record it.
3. `/ar:cache` now holds prompts in T3 Code's Claude sessions by default, as it
   does in the Claude Code terminal and desktop app; 1.0.0rc5 only warned there.
   T3 Code starts a prompt it writes for another agent or a scheduled task with
   `[T3 Code: `. In Claude and Codex sessions autorun now treats such a prompt
   as written by an agent, not by you. `/ar:cache` never checks it, and it no
   longer counts as your reply to a task that autorun marked as waiting on you.
   Such prompts were 661 of the 2,988 T3 Code prompts in the maintainer's Claude
   Code history.
4. In Pi and Pi-based Prime Agent, a response from an OpenAI model now gets an
   assumed 1-hour cache lifetime instead of 5 minutes; OpenCode, checked for the
   first time (Changed item 10), uses the same rule. A Pi response counts as
   OpenAI's when its recorded API, or else its provider, contains `openai`; an
   OpenCode response, when its provider ID does. In the maintainer's
   OpenAI-backed Pi sessions, 102 of 111 requests (92%) sent after 30-40 idle
   minutes still read the cache, so the 5-minute guess warned while the cache
   was usually still live. OpenAI's prompt-caching guide gives GPT-5.6 and later
   a 30-minute minimum.
5. In Codex and in Pi and Prime Agent before 0.10.0, a prompt checked against an
   assumed lifetime (the OpenAI 1 hour of Changed item 4, or Codex's, Changed
   item 7) is held only once the idle time reaches twice that lifetime: 2 hours
   for a 1-hour guess. To change the factor, set
   `cache_guard_assumed_hold_factor` in `~/.autorun/autorun.config.json`
   (default 2.0; 0 never holds on an assumed lifetime) and run
   `autorun --restart-daemon`. The 5-minute default lifetime never holds. In
   OpenAI-backed Pi sessions idle 2-4 hours, 2 of 31 next requests still read
   the cache.
6. `/ar:cache` can now hold a prompt you type in Pi's terminal UI, and in Prime
   Agent before 0.10.0, which runs Pi; 1.0.0rc5 could only warn there. Pi
   records no cache lifetime, so a hold needs one: one you set, for example with
   `/ar cache set age 1h`, or the OpenAI 1 hour (Changed item 4), which holds
   after 2 idle hours (Changed item 5). Otherwise Pi warns, as before. On a
   hold, autorun does not send the prompt, shows the reason, and puts the text
   back in the editor, so Enter sends it. `/ar cache ok` also sends it. Pi's
   print mode (`pi -p`) warns unless you opt in with `/ar cache global on` or by
   setting `"cache_guard_expired_prompt_action": "block"` in
   `~/.autorun/autorun.config.json`, and even then holds only under the same
   lifetime rule. Prompts sent over Pi's RPC mode or by another extension, and
   messages queued during a turn, are not checked. Prime Agent 0.10.0 and later
   has no hooks, so autorun cannot check it.
7. `/ar:cache` now warns in Codex, whose session files it could not read before.
   It assumes a 1-hour cache lifetime. After Codex compacts a conversation, it
   skips the check until the next response. Codex sessions warn by default,
   because Codex's hook input does not say whether a person or an agent wrote a
   prompt. T3 Code's subagent threads carry no `[T3 Code: ` mark, and 542 of the
   549 Codex sessions on the maintainer's machine were such threads. After you
   opt in with `ar:cache on` (or `ar:cache global on`), Codex holds once the
   session has been idle 2 hours (Changed item 5), or past a lifetime you set,
   for example with `ar:cache set age 30m`. With `ar:cache global on`, prompts
   in T3 Code's Codex subagent threads are held too.
8. `/ar:cache` now warns in Gemini CLI. It reads Gemini CLI 0.51 session files
   and the older single-file `.json` sessions, which it skipped before, and
   assumes a 30-minute cache lifetime. In the maintainer's Gemini CLI sessions,
   the next request still read the cache in 46% of 94 requests sent after 10-30
   idle minutes and in 15% of 20 sent after 30-60 minutes. Gemini CLI and Qwen
   Code count cached tokens inside the prompt total, and autorun no longer
   counts them twice when it sizes the conversation. Qwen Code already warned in
   1.0.0rc5 and assumes a 5-minute lifetime. Neither can hold a prompt.
9. `/ar:cache` now warns in Antigravity (`agy`), using the token counts its
   transcript records. It assumes the 5-minute default lifetime unless you set
   one, for example with `/ar:cache set age 30m`, and never holds. In the
   maintainer's Gemini-backed Antigravity sessions, some requests still read the
   cache after 47 minutes and after 2 hours, and others missed it after 5
   minutes, so autorun does not assume a longer lifetime.
10. `/ar:cache` now warns in OpenCode. Before each prompt you type, the plugin
    reads the newest response's token counts from OpenCode. It assumes a 1-hour
    lifetime when the provider ID contains `openai` and 5 minutes otherwise,
    unless you set one with `ar:cache set age`. It never holds: in OpenCode
    1.18.31, a prompt the plugin stops gets "Unexpected server error" (HTTP 500)
    and the reason is not shown.
11. `/ar:cache status` now says "tool-time thresholds disabled" where it said
    "disabled", which read as if the prompt-time hold were off. Tool-time
    thresholds are the optional checks made before tool calls.

### For contributors

1. The Pi and Prime Agent extension checks a typed prompt in Pi's `input` event.
   1.0.0rc5 checked in `before_agent_start`, which cannot cancel a prompt.
2. The Codex reader takes the newest usable `token_count` event in the rollout
   file and stops at a `compacted` item. It read token counts from 547 of the
   maintainer's 549 rollouts; the other 2 end in a compaction with no later
   response.
3. The Gemini CLI reader handles
   `~/.gemini/tmp/<project>/chats/session-*.jsonl`, including messages inside
   `{"$set": {"messages": [...]}}` lines.
4. The Antigravity reader opens the `transcript.jsonl` named by the hook's
   `transcriptPath`, takes the newest `PLANNER_RESPONSE` row with
   `input_tokens`, and adds its `cache_read_tokens`.
5. The OpenCode plugin reads `client.session.messages` (newest 4 messages) and
   forwards the newest assistant record with token usage.
6. Assumed lifetimes are `~/.autorun/autorun.config.json` keys:
   `cache_guard_openai_assumed_lifetime_seconds` (3600) and
   `cache_guard_gemini_assumed_lifetime_seconds` (1800). Codex records always
   get the OpenAI value. Pi, Prime Agent and OpenCode records get it when
   `message.api`, else `message.provider` (OpenCode's `providerID`), contains
   `openai`, ignoring case.

## [1.0.0rc5] - 2026-12-06

1.0.0rc5 fixes defects found in 1.0.0rc4, including one that lost data:
uninstalling or upgrading 1.0.0rc4 could delete files you had added to a skill
or extension folder that autorun installed, and kept no copy. The release also
fixes the Claude desktop app's task list, hooks run through the `autorun`
command in that app, stale Codex skill copies, autorun's own state writes on a
full disk, and one hook failure under load on Linux. Three behaviors change:
`/ar:cache` now holds an expired-cache prompt by default in the Claude Code
terminal and the Claude desktop app; `/ar:ok` takes several quoted patterns in
one command; and Pi agents started by pi-subagents 0.68.0 or newer now get
autorun's tool checks (Fixed item 8). Read Upgrading item 1 before you upgrade
if you keep your own files in a folder autorun installed.

### Upgrading from 1.0.0rc4

1. If you keep your own files in a skill or extension folder that autorun
   installed, do not run 1.0.0rc4's `autorun --uninstall` before you upgrade:
   that version deletes them with the folder (Fixed item 6). The install
   commands replace 1.0.0rc4 in place, and 1.0.0rc5 copies such a folder to
   `~/.autorun/installer/backups/` before it removes or replaces it. That copy
   does not cover every case: copy a file elsewhere first if it has an ordinary
   name such as `notes.md` in a folder without an autorun marker, has the name
   of a harness's own record (`qwen-extension.json`,
   `.gemini-extension-install.json`), or sits in a `.venv` folder inside a
   Claude plugin cache version.
2. Quit and relaunch each coding CLI or app autorun is installed in, then start
   or resume a session: a running session keeps the hooks it loaded when it
   started. Config files, task state and `/ar:` commands carry over. If you used
   the Claude Code marketplace route and never installed
   `autorun-skills@autorun` (added in 1.0.0rc4), run
   `claude plugin install autorun-skills@autorun`; the marketplace update
   command updates `ar` only.
3. In the Claude Code terminal and the Claude desktop app, a prompt sent after
   the prompt cache expired, on a context of 100,000 tokens or more, is held
   once when the cache lifetime is known. Send the same text again to proceed,
   or run `/ar:cache warn` (one session) or `/ar:cache global warn` (every
   session without its own setting) to get the 1.0.0rc4 warning back (Changed
   item 1).
4. autorun now keeps an 8 MiB file, `~/.autorun/disk.reserve`, while the disk
   has room (Fixed item 4). To turn it off, put `{"disk_reserve_bytes": 0}` in
   `~/.autorun/autorun.config.json`, run `autorun --restart-daemon`, then delete
   the file; the setting stops autorun creating it but does not remove one that
   exists.

### Changed

1. In the Claude Code terminal and the Claude desktop app, `/ar:cache` now holds
   a prompt sent after the prompt cache expired. 1.0.0rc4 warned and sent it;
   two Claude desktop prompts re-wrote 279k and 741k cached tokens that way. A
   prompt is held when the conversation is 100,000 tokens or more
   (`/ar:cache set expired-min-tokens` changes that) and the cache lifetime is
   known, from the session's record or from `/ar:cache set age`. Send the same
   text again to send it once, or run `/ar:cache warn` to get the warning back
   in that session.
2. Claude Code started another way (by T3 Code, for example) and the other
   coding CLIs warn by default; `/ar:cache on` makes such a session hold where
   its prompt hook can stop a prompt. A hold you asked for, with `/ar:cache on`
   in this release or in 1.0.0rc4, or with `cache_guard_expired_prompt_action`
   set to `block` in the config file, still applies in those sessions. A setting
   from an earlier release that records only that the guard is on does not, and
   those sessions warn. In the config file, `cache_guard_expired_prompt_action`
   takes `block`, `warn` or `off`; any other value is logged and treated as
   `block`.
3. After a hold, `/ar:cache ok` sends the held prompt in its place: in Claude
   Code a slash command is itself a model request, so that request answers the
   held prompt, and no pass is left over for a later expiry. A held prompt over
   9,000 characters is not sent that way; resend it. With nothing held,
   `/ar:cache ok` lets the next prompt through. `/ar:ok cache`, that exact
   lowercase word, does the same as `/ar:cache ok`; to allow a shell command
   literally named `cache`, quote it: `/ar:ok 'cache'`. Resending a held prompt
   also uses up a waiting `/ar:cache ok`, so a leftover `ok` cannot pass a later
   prompt unseen; the same text keeps passing until the next response, as
   before. A prompt that 1.0.0rc4 held just before the upgrade still passes when
   it is resent, with a notice saying what the send costs.
4. A manual `/compact` after the cache expired is held the same way, because
   summarizing re-sends the whole old context: one such `/compact` re-sent 356k
   tokens 73 minutes into a 1-hour cache. Run the same `/compact` again to
   proceed. An automatic compaction is never held, since blocking it would leave
   the context over its limit. After a compaction, the next prompt is not held
   for the context it replaced; the check resumes with the next response.
5. The hook cannot tell text you type from text a program types into a terminal
   session (`tmux send-keys`, or a script driving the terminal), so such text is
   held the same way. Have the program send the text twice, or run
   `/ar:cache warn` in that session, or `/ar:cache global warn` for every
   session without its own setting.
6. `/ar:ok` takes several literal patterns in one command when each is quoted:
   `/ar:ok 'git push' 'gh pr create' 'gh pr edit' 72h` allows all three for 72
   hours, where 1.0.0rc4 needed three commands and rejected the second quoted
   string. The count, duration or `perm` word applies to every pattern, and
   nothing is stored if one pattern is invalid. Every form 1.0.0rc4 accepted
   means what it did: an unquoted `/ar:ok git push` is still one pattern, and an
   unquoted word that is not a count, duration or `perm` is still an error. A
   quoted pattern that reads as a scope, such as `'5m'`, is taken as the scope
   when it follows another pattern, as before, so put it first or in its own
   `/ar:ok` command. The same applies to a pattern that contains an escaped
   quote, and a `regex:` or `glob:` pattern must come first. `/ar:no` is
   unchanged.

### Fixed

1. In the Claude desktop app's Code tab, autorun no longer pushes the session
   toward TaskCreate when the app has given it its own plan list,
   `mcp__ccd_turn__update_plan`. The app tells the model to use that list
   instead of the Task tools, and autorun's SessionStart message used to say the
   opposite. A desktop session now gets a conditional instruction: use the plan
   list if the session has it, otherwise load the Task tools as before. Once
   autorun sees the session call `mcp__ccd_turn__update_plan` (the call itself,
   not the tool merely being available), it names that list outright in its
   reply to that call, in a new session and in a resumed one. From then on, for
   that session, autorun no longer refuses to end a turn because Task tool tasks
   are unfinished, no longer reminds about tasks left untouched, and no longer
   lists earlier tasks when the session starts. A desktop session that never
   calls the plan list keeps the Task tools and those three checks, as do
   terminal and SDK sessions.
2. Claude desktop app sessions on a packaged install (PyPI or `uv tool install`)
   reported "autorun is not enforcing task tracking yet". The packaged plugin's
   `hooks/hooks.json` runs hooks as the console command `autorun --cli claude`,
   and `autorun --cli <harness>` forwarded none of the harness variables, so the
   daemon never saw `CLAUDE_CODE_ENABLE_TODO_TOOLS`. It now forwards the same
   four variables as `hooks/hook_entry.py`.
3. Codex now gets this release's skills when an earlier autorun left copies in
   `~/.agents/skills` that lost their `.autorun-owned` marker, for example
   because that directory is kept in git and the marker was ignored. Those
   copies read as your own skills, so the install left them in place and Codex,
   which reads that directory, kept running them instead of its plugin's copies.
   An unmarked copy is now autorun's when every file in it is byte-identical to
   a version autorun installed: the install records what it publishes in
   `~/.autorun/installer/published-trees.json`, a file outside the skill folders
   that survives a lost marker, and it carries a list of the skill versions
   autorun committed before that. Such copies are retired and the packaged ones
   take over. The comparison is by content, so a copy of a shipped version that
   you placed there by hand, unchanged, counts as autorun's too. A copy you
   edited, or a skill you wrote, is kept as before, and the warning now says it
   matches no version autorun wrote. A folder that also holds a file of yours is
   kept too, even when the file has a name the comparison skips elsewhere, such
   as `SKILL.md.bak`, `notes~` or `.git/`. Only operating system and Python
   leftovers (`.DS_Store`, `*.pyc` and similar) are ignored in this comparison;
   the backup in item 6 skips a longer list. The record of what the install
   published is taken from the copy autorun staged, before it becomes visible,
   so an edit you save right after an install cannot be mistaken for autorun's
   own text. One case is not handled: an old skill folder whose name differs
   from the shipped one only by letter case (`Commit` against `commit`) is not
   recognized as the earlier copy. On a case-sensitive filesystem it is left
   beside the new folder. Nothing is deleted.
4. When a full disk stops autorun from opening or saving its own state or
   starting its daemon, autorun now deletes a reserve file it keeps for that
   purpose and tries once more; the limits are listed at the end of this item.
   On 2026-11-13 SQLite could not create its `-wal` and `-shm` files
   (`unable to open database file`) and every tool call was refused, so the
   agent that had to free space could not run a command; on 2026-11-15 a full
   disk also stopped the daemon from starting, because creating `daemon.flock`
   failed with ENOSPC. autorun now keeps `~/.autorun/disk.reserve`, 8 MiB
   (`disk_reserve_bytes`; 0 stops autorun creating it), created while the volume
   has four times that free. When opening the SQLite state database, saving the
   JSON state file, taking the daemon lock or creating the daemon's socket fails
   on a volume with under half the reserve free, or with a disk-quota error
   (EDQUOT) on the reserve's volume, autorun deletes the reserve and retries
   once; the daemon recreates it when space returns. A real full volume that
   made the 1.0.0rc4 daemon degrade every tool call (`state_evaluation_failed`)
   now runs them normally. Guarded deletions still need `/ar:ok rm` typed by
   you, which works again once state can be written. The reserve has limits. It
   does not cover a write that fails inside an open SQLite transaction. It frees
   bytes, not inodes, so a volume that has run out of inodes is not helped. On a
   volume with snapshots or transparent compression, deleting it may free less
   than 8 MiB. For the JSON save, the daemon lock and the daemon's socket, only
   an out-of-space error on the reserve's own volume releases it; a permission
   error on a nearly full disk leaves it in place. A state file reached through
   a symlink onto another volume is not covered. Creating or releasing the
   reserve cannot itself raise an error: a failure there is logged and ignored.
   When the daemon lock cannot be created, the log warning now names the lock
   path and the error number (for example `errno 28, No space left on device`).
   It used to print `(NFS?)` and the error text with no path.
5. A hook sent while the daemon's connection queue is full is now retried
   instead of failing with "Daemon accepted the request but did not answer:
   ConnectionResetError('Connection lost')". On Linux such a connection attempt
   returns a socket that never connected, and the request written to it went
   nowhere. 1.0.0rc4 retried this when the first read failed (EINVAL) but not
   when the first write did. `ipc.connect` now asks the socket for its peer and
   reports a socket without one as a refused connection, before anything is
   sent, so the client waits and reconnects.
6. Uninstalling or upgrading autorun deleted a skill or extension folder it had
   installed together with files you had added to it, with no copy. This covered
   names such as `SKILL.md.bak`, `notes~`, `.git/` and `__pycache__/`, which the
   install's ownership check skipped, and it happened on uninstall, on upgrade,
   when the install adopted a folder, with `--force`, and when the install
   replaced a folder it had proven to be its own with a link. Before it removes
   or replaces a folder, autorun now looks through it once. If it finds a file
   that is not one autorun installed, it copies the folder to
   `~/.autorun/installer/backups/` first. It ignores files an operating system
   or Python regenerates (`.DS_Store`, `._*`, `Thumbs.db`, `*.pyc`), test and
   lint caches (`.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `htmlcov`,
   coverage files), and the `.venv` of an old Claude plugin cache version, so an
   ordinary upgrade makes no backup. Four limits remain. In a folder that has no
   autorun marker and is known to be autorun's only from a harness's install
   record, a file of yours under an ordinary name such as `notes.md` is still
   not covered. A file of yours that carries the name of a harness's own record
   (`qwen-extension.json`, `.gemini-extension-install.json`), or sits in a
   `.venv` folder below the top of a Claude plugin cache version, is treated as
   that record or runtime: it does not cause a backup, and the `.venv` content
   is left out of one made for another file. A named pipe (FIFO) inside a skill
   or extension folder, under a name the install reads, makes the install wait
   forever on it; stop that install, remove the pipe and run it again. And apart
   from a forced refresh of a Claude plugin cache, the install output does not
   name the backup it made, so look in `~/.autorun/installer/backups/` after an
   upgrade or uninstall if you kept files in an autorun folder.
7. Starting a session cost more CPU the more sessions the daemon had cached.
   Each state write scanned every cached key of every session, and each
   `get_session_manager()` call resolved the state directory path again, about
   seven times per hook. A write now looks up only its own session's keys, and
   the resolved path is remembered per unresolved input. On macOS 300 session
   starts drop from about 0.31 s to about 0.28 s of CPU, and the cost no longer
   grows with the number of cached sessions. A state directory symlink that is
   retargeted while the daemon runs is not noticed until it restarts.
8. Pi agents started by the pi-subagents add-on ran tools without autorun's
   checks unless each role was set up to load autorun. With pi-subagents 0.68.0
   or newer, autorun now registers itself with the add-on so the agents it
   starts load autorun without that setup, and Pi without the add-on works as
   before. autorun still cannot tell a foreground child agent apart from its
   parent session.
9. `autorun --status` now uses the `--skill-placement` value you give it. It
   accepted the option and ignored it, so after
   `autorun --install --skill-placement both` a status check listed every shared
   skill copy as `retire ... no longer shipped` and exited 1. The option still
   applies only to the command it is given to: a later `autorun --install`
   without it returns to the placement set in the environment or the config
   file, or to the default, and under the default it removes those shared
   copies.
10. `autorun --status` reported `FAIL Claude cache ar@autorun <version>` and
    `pdf-extractor@autorun <version>`, listing hundreds of files, when Claude's
    plugin cache had been written the other way: from a source checkout
    (`python -m autorun --install`) when the check ran from the installed
    `autorun` command, or the other way round. Nothing was wrong with the files;
    the two routes install different layouts. Such a cache is now checked
    against the file hashes autorun recorded when it wrote it. An edited or
    deleted file still fails, and an intact cache now gets a warning that names
    the route that wrote it.

### For contributors

1. A tmux test failed once per run on GitHub's `ubuntu-latest` after it moved to
   Ubuntu 26.04 (tmux 3.6a): the suite's private tmux server exited when a test
   closed its last session, and the next test's first command raced that exit.
   `tests/conftest.py` now writes a `tmux.conf` with `exit-empty off`, and the
   server runs for the whole pytest session.
   `test_the_private_tmux_server_outlives_its_last_session` covers it.
2. `test_session_targeting_regression.py` sent Ctrl-C to a shell that had not
   yet installed its signal handlers on the same runners, which closed the
   session. `setup_method` now checks that `new-session` succeeded and waits for
   a shell prompt, and a failed send reports the server's sessions and panes.
3. `test_revision_3_upgrade_cost` in `test_state_store_benchmark.py` timed one
   migration per size and failed when a shared runner stalled once. It now
   builds three fresh stores per size and keeps the fastest.
4. `test_300_session_starts_need_less_cpu_than_the_start_deadline` stopped
   measuring at `<=` while asserting `<`, so a pass exactly at the 2 s deadline
   failed with `assert 2.0 < 2.0` and no detail. The early exit now uses `<`,
   and the failure message lists every pass to four decimals.
5. `test_host_task_list.py` pins that a Codex, Gemini, Qwen, Pi, or any other
   non-Claude harness started inside a Claude desktop session ignores the
   inherited `CLAUDE_CODE_ENTRYPOINT` and `CLAUDE_CODE_TERMINAL_MCP_TOOLS`
   variables. `test_install_provenance.py` and `test_install_fs.py` pin the
   no-loss and no-backup-for-junk rules of Fixed items 3 and 6.
6. `scripts/release_notes.py` now puts the two `uv tool install` commands first
   in the generated Upgrading section and the Claude Code marketplace route
   second, labeled "Claude Code only".
7. `installer/claude.py:from_checkout` tells the two Claude cache layouts apart
   by payload files under `src/`, which the built package never has
   (`build_support.BUNDLED_PLUGIN_EXCLUDES`), ignoring the bytecode a packaged
   refresh leaves there. `test_install_status.py` covers Fixed item 10 for both
   plugin shapes, both directions, an edited file, a cache with no receipt, and
   leftover bytecode.
8. `platforms.forwarded_harness_env_names()` lists the variables both hook paths
   forward (Fixed item 2), and a test fails if the copy in `hooks/hook_entry.py`
   differs.

## [1.0.0rc4] - 2026-11-15

autorun adds safety guards for destructive shell commands, task tracking, file
policies, and `/ar:` slash commands to AI coding CLIs. The PyPI package is
`autorun-ai`; the command, the import package, and the marketplace are
`autorun`.

autorun 1.0.0rc4 changes command names, skill ownership, task-state handling,
harness hooks, tmux targeting, and same-version Claude cache repair. It ships
three marketplace plugins and supports Claude Code, legacy Gemini CLI, Google
Antigravity, Qwen Code, Codex CLI, Pi, Prime Agent, ForgeCode, and OpenCode.
Runtime blocking works only in harnesses that expose prompt, tool-call, and Stop
hooks. A Stop hook runs when an agent tries to end its turn; autorun uses it to
hold the agent until its tracked tasks are finished and verified. ForgeCode and
Prime Agent 0.10 receive guidance and skills but cannot enforce those policies.

Read Upgrading and Highlights first. Changed and Removed list behavior and
command changes. Fixed (numbered, so items can cite each other) and For
contributors are reference.

### Upgrading from 1.0.0rc3

1. Quit and relaunch each installed coding CLI or app and start a new session;
   each session reads its hooks only when it starts. `autorun --install`
   publishes `ar`, `autorun-skills`, and `pdf-extractor`. If you used the Claude
   Code marketplace route, also run
   `claude plugin install autorun-skills@autorun` before relaunching, because
   the marketplace update command updates `ar` only. `autorun --install` also
   restarts the daemon; until the daemon runs rc4, a busy daemon still blocks
   tool calls as in rc3 (Fixed item 125).
2. Replace retired command names in instructions and automation (written here in
   Claude Code's `/ar:` spelling; Codex writes `ar:status`, Pi and Prime Agent
   `/ar status`, OpenCode and ForgeCode `/ar-status`, and README lists the
   rest): `/ar:task-status` becomes `/ar:task status`; `/ar:task-ignore` becomes
   `/ar:task ignore`; `/ar:st`, `/ar:afst`, `/ar:blocks`, and `/ar:globalstatus`
   become `/ar:status`; `/ar:a`, `/ar:allow`, and `/ar:afa` become
   `/ar:file allow`; `/ar:j`, `/ar:justify`, and `/ar:afj` become
   `/ar:file justify`; `/ar:f`, `/ar:find`, and `/ar:afs` become
   `/ar:file existing-only`; `/ar:run` and `/ar:autorun` become `/ar:go`;
   `/ar:gp`, `/ar:proc`, and `/ar:autoproc` become `/ar:goprocess`; `/ar:x`
   becomes `/ar:stop`; `/ar:sos` becomes `/ar:estop`; `/ar:pn` becomes
   `/ar:plannew`; `/ar:pr` becomes `/ar:planrefine`; `/ar:pu` becomes
   `/ar:planupdate`; `/ar:pp` becomes `/ar:planprocess`; `/ar:pe` becomes
   `/ar:planexport`; and `/ar:globalok`, `/ar:globalno`, and `/ar:globalclear`
   become `/ar:ok --global`, `/ar:no --global`, and `/ar:clear --global`.
   Retired spellings remain accepted only where the harness forwards them; help
   and command output use the current names. The deleted `/ar:gc` and `/ar:ph`
   command documents are replaced by the `/ar:commit` and `/ar:philosophy`
   skills. The deleted `/ar:tm`, `/ar:tmux`, `/ar:tt`, and `/ar:ttest` command
   documents are replaced by the `/ar:tmux` skill or `autorun tmux list` and
   `autorun tmux send`. The deleted `/ar:gemini` and `/ar:test` commands have no
   replacement.
3. Remove obsolete entries from `~/.autorun/autorun.config.json` (or from
   `$AUTORUN_HOME`, if you set it; skip a file or entry you do not have):
   `stage1_completion`, `stage2_completion`, `stage3_completion`,
   `recheck_template`, `plan_accepted_marker`, `monitor_stop_delay_seconds`,
   `task_staleness_no_tasks_threshold`, `task_staleness_threshold`,
   `shared_agents_plugins_subdir`, `delegation_ttl_seconds`, and
   `ghost_clear_injection_template`. Also remove
   `ghost_clear_min_consecutive_blocks` and `ghost_clear_hash_length` from
   `task-lifecycle.config.json` in the same directory.
4. Update skill references. Eleven general skills now belong to the
   `autorun-skills` plugin: `ai-skill-builder`, `cli-demo-recorder`,
   `function-signature-and-parameter-guidance`, `mermaid-diagrams`,
   `streamline-text`, `synthesize-project-requirements`,
   `task-lifecycle-workflow`, `test-fixes-in-parallel`, `tmux-automation`,
   `write-decision-ready-technical-reports`, and `write-durable-goal-prompts`.
   Claude lists them with the plugin name, such as
   `/autorun-skills:streamline-text`; other agents use the plain name. Rename
   `parallel-subagent` references to `test-fixes-in-parallel`.
5. Replace the retired tmux commands with the `/ar:tmux` skill or the CLI. Run
   `autorun tmux list`; its A, B, and C labels change when panes open or close,
   so target a pane id such as `%3`. Send with
   `autorun tmux send --to %3 -- continue`. `--to` accepts one pane id,
   comma-separated pane ids, `all`, or `awaiting-input`; letter targets are
   refused. A marketplace-only Claude Code install has no `autorun` on `PATH`;
   use `commands/tmux-exec` in the plugin, which takes the same arguments.
6. Review policies for plain `grep`, `find`, `cat`, `head`, `tail`, and
   `echo ... > file`: autorun no longer changes those commands by default, so
   they run normally unless another rule blocks them. To block every `cat`
   command, run `/ar:no --global cat`. The `find` guard still blocks `-delete`,
   `-fprint`, `-fprint0`, `-fprintf`, and `-fls`.
7. Claude Code only: if you installed an earlier rc4 build under the same
   `1.0.0rc4` version number, first stop anything else that writes the Claude
   plugin cache (another `autorun --install`, a Claude plugin update, your own
   edits to cached files) and copy any customization of a cached file elsewhere.
   Then run `autorun --install --force`; a marketplace-only install has no
   `autorun` command, so run one of the `uv tool install` commands above first.
   The installer refreshes the cache in place, keeps its version directory and
   `.venv`, and backs up files detected as edited or unproven when the refresh
   selects them. It prints every backup path. If another install is refreshing
   the same cache, it prints a waiting notice and waits up to 600 seconds by
   default; after a timeout, wait for the other install to finish and rerun this
   command.

### Highlights

1. When an agent needs your decision, it prints
   `AUTORUN_TASK_AWAITING_USER(7): <the decision it needs>` on its own line,
   where 7 is the number of the task it waits on. autorun saves the question and
   lets the Stop request continue through the remaining completion checks. Your
   next prompt or an explicit task update restores the work's previous status.
2. A task the agent marks `AUTORUN_TASK_DELEGATED(<id>)` stays assigned to its
   subagent until that subagent's own stop (the `SubagentStop` event), its
   matching process exits, or a task update provides new evidence. A fork receives only
   work that existed when it was created, while work started in a side
   conversation stays there. The fourth consecutive Stop with no tool call may
   pass the loop guard, but it never marks work complete or ignored. A user
   prompt or a tool call in the main conversation resets the sequence.
3. rc3 can still read the SQLite state: rc4 keeps `user_version` 2 and records
   its own schema revision 3. Startup changes supported task definitions without
   copying all task rows. If SQLite refuses that change, autorun stores newer
   statuses in a form older builds can read. `autorun --state-status` reports
   the repair state. Run `autorun --state-rebuild-tasks` only if that report
   prints an `upgrade fallback` line, and only after stopping every daemon that
   uses the store.
4. Each harness gets autorun's notices through its own channel. Qwen shows
   allowed-Stop notices through `systemMessage`; Antigravity routes prompt
   policy and deferred Stop notices through `PreInvocation`; Pi and Prime Agent
   versions before 0.10 carry lifecycle notices; Codex installs compaction and
   parent-conversation delegation hooks; and OpenCode handles prompt, Stop, and
   compaction events. Prime Agent 0.10 receives guidance and skills only.
5. Permission-changing chat commands reject input from models, subagents, and
   replayed automation: they cannot grant `/ar:ok`, change file policy, disable
   the cache check, or pause task enforcement. OpenCode has no prompt-origin
   field, so there autorun treats a root, non-synthetic prompt as user input
   (Changed item 10).
6. autorun checks at prompt time whether the prompt cache has expired. By
   default it only warns, once the context reaches 100,000 input tokens, and
   only where the harness supplies usable cache lifetime and transcript data.
   `/ar:cache on` requests blocking where supported; resending the same blocked
   prompt lets it proceed.
7. `autorun tmux list` discovers foreground panes for every registered harness.
   `autorun tmux send` types literal text, presses Enter separately, refuses
   dialogs and panes mid-turn, and fails when submission or readback cannot be
   confirmed.
8. Wheel and source installs make `ar`, `autorun-skills`, and `pdf-extractor`
   available together. General skills are under `autorun-skills`, while skills
   used by autorun commands remain available through `ar`.
9. Same-version Claude repair has three rc4 limits. A file changed after backup
   verification but before replacement can lose that last change without a
   matching backup. A hook that runs while a changed build reinstalls the cache
   `.venv` can fail to import autorun; tool gates deny, while lifecycle events
   continue with an `[autorun]` notice. After an interrupted refresh, bytes that
   equal the previous autorun version are treated as untouched. Stop cache
   writers before repair, wait for an active install to finish, and copy any
   previous-version customization elsewhere before rerunning.

### Changed

1. autorun no longer redirects `grep`, `find`, `cat`, `head`, `tail`, or
   `echo ... > file` by default. They follow your shell and harness permissions
   unless another rule matches. For a command-wide block, add a custom `/ar:no`
   rule; it applies to the session, or to every session with `--global`.
2. autorun now blocks `git stash clear`, which deletes every stash, while a
   stash exists, as it already did for `git stash drop`.
   `/ar:ok 'git stash clear'` allows it once.
3. `/ar:no` reads patterns like `/ar:ok`: `/ar:no git push` blocks `git push`,
   not `git`, and revokes an `/ar:ok git push` allow. A custom message needs a
   quoted, `regex:`, or `glob:` pattern, such as
   `/ar:no "rm" use trash instead`.
4. autorun blocks a shell that runs a script piped or substituted straight from
   `curl` or `wget` (`curl ... | sh`, `wget -qO- ... | bash`,
   `bash <(curl ...)`, `bash -c "$(curl ...)"`), because it cannot check a
   script it never sees. Download it, read it, then run it; `/ar:ok bash` (or
   your shell) allows one run.
5. autorun reads rule files (`.claude/autorun.*.local.md`) from the session's
   directory and each parent up to the repository root, nearest first, then from
   `~/.claude/`. Outside a repository it reads the session's directory, then
   `~/.claude/`.
6. Skills now install by default into each harness's own plugin, extension, or
   package folder, not the shared `~/.agents/skills` tree. General-purpose
   skills belong to the separate `autorun-skills` plugin. autorun keeps and
   reports edited or unowned copies, and `--skill-placement both` also writes
   the shared tree.
7. `autorun-skills` ships eleven general-purpose skills. `ar` keeps the seven
   that autorun commands use: `plannew`, `planrefine`, `planupdate`,
   `planprocess`, `commit`, `philosophy`, and `tmux`.
8. The safety guards mitigate mistakes by cooperative models. They are not an
   operating-system sandbox or a security boundary, and host permissions,
   harness behavior, and commands outside configured rules still apply.
9. Prime Agent 0.10 runs on a Rust runtime without Pi's extension API. autorun
   installs guidance and skills there but cannot enforce prompt, tool, Stop,
   subagent, permission, or compaction policy. Use Pi or another harness with
   prompt, tool-call, and Stop hooks when you need runtime enforcement.
10. OpenCode has no prompt-origin field, so autorun treats a non-synthetic root
    prompt (checked through `parentID` and synthetic parts) as user input.
    Another plugin or API client can send the same shape, so this is not an
    authentication boundary.
11. On OpenCode 0.6.0 and newer, a blocked Stop can start a new turn through
    `client.session.prompt`; 1.0.111 and newer try `client.session.promptAsync`
    first. A client with neither method can only show the denial through its
    warning toast or structured log API, so upgrade OpenCode; until then the
    Stop block is a warning only and you must continue manually.
12. Blocking on an expired prompt cache has not been checked against cache
    lifetimes recorded in real sessions, so prompt-time cache expiry stays
    `warn` by default, and missing lifetime, usage, or transcript data passes.
    `/ar:cache status` shows the policy; `/ar:cache on` requests blocking where
    the harness supports it.
13. The default test suite simulates bursts of 60 to 300 sessions against a
    sandboxed daemon, and the opt-in `scripts/load_gate.py` runs 60, 100, and
    200. No quiet-machine capacity, latency, or stability measurement is
    published for this release.
14. Restarting the daemon while 100 sessions send hook calls is slower than in
    an earlier 1.0.0rc4 development build. On one loaded machine, over six
    alternating runs per build, `autorun --restart-daemon` took a median 7.0
    seconds with this release against 5.7 seconds with the earlier build. During
    each restart a median of 12 of about 330 hook calls got no daemon decision:
    autorun refused those tool calls with the daemon-unavailable message and
    lifecycle hooks continued. No run allowed a guarded command. Retry a refused
    tool call after the restart finishes.

### Removed

1. autorun removed 13 configuration keys that had no current behavior: the 11 in
   `autorun.config.json` and the 2 in `task-lifecycle.config.json` that
   Upgrading step 3 lists.
2. autorun removed legacy unprefixed command registrations and duplicate command
   documents. Help, manifests, and output show one name per command; retired
   `/ar:` spellings are still accepted as input where the harness forwards them
   (Upgrading step 2 lists the replacements).
3. autorun removed the `autorun.main`, `autorun.ai_monitor`, and
   `autorun.tmux_injector` launchers and the shadowing
   `plugins/autorun/autorun.py`. Use `autorun` or `python -m autorun`.

### Fixed

1. `autorun --install` treated an empty `~/plugins/ar` as yours, registered
   Codex's `ar` plugin there anyway, and reported success, leaving Codex a
   plugin with no files (`ls -A ~/plugins/ar` printed nothing). It now fills an
   empty directory, and still leaves alone a directory that has content or is
   reached through a symlink.
2. Before Qwen Code first ran, `autorun --install` silently left
   `tools.todoWrite.enabled` off in `~/.qwen/settings.json`, disabling
   `todo_write` and enforcement until a second install. One now suffices.
3. `extract-pdfs` on a folder whose subfolders held same-named PDFs
   (`a/report.pdf`, `b/report.pdf`) wrote one `report.md`: it skipped the second
   PDF as already extracted, or with `--no-resume` overwrote the first. Output
   now mirrors the input folders, and folder mode honors `--format txt`, which
   it ignored.
4. With only the `pdf-llm` or `pdf-gpu` extra installed, `extract-pdfs`
   contradicted `--list-backends` with "No extraction backend installed". It now
   tries every installed backend.
5. With two sessions planning in one project, leaving plan mode in one session
   backed up the other's plan. After an accept that cleared context, autorun
   exported the other session's unfinished plan as accepted and filed the plan
   you accepted as not accepted. Each session now uses its own newest plan.
6. `/ar:planexport dir` falsely reported absolute exports as "Plan export FAILED
   ... NOT archived" and created project-local `~` for `~/...`. Both now work.
7. With `/ar:planexport rejected off`, a plan you never accepted was written to
   the `notes/` folder, which is for accepted plans. It is no longer written
   anywhere.
8. `/ar:planexport status` showed `notes` as the export folder for the older
   `output_dir` key, although exports went to the configured folder. It now
   shows the actual folder.
9. Commands started through a wrapper or a shell skipped every guard:
   `nohup rm -rf x`, `time rm -rf x`, `echo x | xargs rm -rf`,
   `bash -lc 'rm -rf x'`, a multi-line `bash -c`, `bash <<EOF`,
   `echo '...' | sh`, `eval`, and `find ... -exec rm` all ran unchecked. autorun
   now checks the command inside these, and inside `command`, `exec`, `doas`,
   `pkexec`, `stdbuf`, `strace`, `ltrace`, `watch`, `fakeroot`, `firejail`, and
   `bwrap`.
10. `git clean --force` and `git add --all` bypassed the rules for
    `git clean -f` and `git add -A`. The long forms now match, and
    `/ar:ok 'git clean -f'` also allows `--force`.
11. A commit message passed through a heredoc with a quoted delimiter, such as
    `<<-'EOF'` or `<<'END-MSG'`, was read line by line as commands, so a message
    line like `rm stale helper` was blocked as `rm`.
12. autorun approved a Bash command starting with `/ar:` without checking it, so
    `/ar:x; rm -rf ~/important` ran the `rm`.
13. After `/ar:ok rm`, `rm -rf build && git push --force origin main` ran, force
    push included. An allow now covers only the commands in the line that it
    matches.
14. A one-use `/ar:ok` could be spent more than once: by two hooks at the same
    moment, or by repeating the same call less than a second apart, without
    limit.
15. On Codex, setting `codex_plugin_source_dir` moved autorun's plugin but not
    its entry in `~/.agents/plugins/marketplace.json`, so Codex looked where the
    plugin no longer was. The entry now follows the setting. autorun refuses a
    location outside your home folder, which Codex refuses, before writing
    anything, and leaves alone a `~/plugins/ar` it did not create, keeping it
    out of the marketplace and naming it in a warning.
16. Some installs removed what another harness or plugin still used.
    `autorun --install --gemini` removed Antigravity's
    `~/.gemini/config/plugins/ar`. With a Codex-type custom harness,
    `autorun --install --claude` removed `~/plugins/ar` while the marketplace
    still listed it. An install without `--custom-harness` removed the extension
    of a Gemini-type harness given only by that flag, and
    `autorun --uninstall pdf-extractor` removed `ar`'s old marketplace entry.
    Each run now changes only the harnesses and plugins it was given.
17. An interrupt or a full disk at the wrong moment of an install, or of
    `autorun --uninstall --force`, could delete the only copy of a directory
    being replaced, such as your own `commands/` folder. autorun now puts it
    back, or saves it under `~/.autorun/installer/backups/` when its place was
    taken.
18. A `.DS_Store` that Finder wrote into an installed folder made every later
    install report "you edited files we installed (.DS_Store)", and uninstall
    kept the folder. autorun now ignores `.DS_Store`, `._*`, `Thumbs.db`, and
    `desktop.ini`, and a Codex plugin installed from a checkout no longer
    includes its `tests/` folder.
19. Setting
    `AUTORUN_BUG_CLAUDE_CODE_NO_TOKEN_COUNT_FOR_HOOKS_BUG_54673_WORKAROUND_ENABLED`
    to false left autorun's `~/.claude/CLAUDE.md` block. Reinstalling now
    removes it.
20. On Windows, every `autorun --install` ended with "Daemon did not start" and
    exit code 1, because the daemon's start-up program was invalid Python for
    any path containing `\U`, as in `C:\Users\...`. A path containing `'` broke
    it on any system.
21. On Python 3.11 and later, a daemon slower than the response timeout received
    the same hook repeatedly, and the hook reported "Daemon failed to start".
    The Pi, Prime Agent, and OpenCode bridges likewise resent timed-out tool
    calls. Hooks now send once and report a slow answer as "Daemon accepted the
    request but did not answer".
22. When two hooks wrote state at once, the waiting writer reported "has been
    discarded" and message delivery did not retry. autorun now retries it as
    lock contention.
23. In Pi, Prime Agent, and OpenCode, `AUTORUN_DISABLE=1`, the escape every
    block message names, did nothing while the daemon ran, and block messages
    said to retry, which does not help. Both now match the other harnesses.
24. On Antigravity, when an autorun handler failed or timed out on an event
    other than a tool call, such as Stop, autorun sent Claude Code's response
    fields. Failures now use Antigravity's own format.
25. When autorun installed its dependencies in the background for longer than 60
    seconds, the next hook started a second install. It now waits for the first.
26. A hook that fell back to running the `autorun` command logged that command's
    whole output to `~/.autorun/hook_entry_debug.log`. It now logs a bounded
    excerpt.
27. `autorun task gc` deleted sessions containing paused or delegated tasks. It
    now keeps any session with a task it cannot prune.
28. Codex's `update_plan` and Gemini's `write_todos` reset ignored, paused, or
    delegated tasks to pending or in progress. autorun keeps those statuses
    unless the harness reports the task completed or deleted.
29. On Pi and Prime Agent, autorun read its own Stop message, which contains the
    stale-task marker filled with real task ids, as the agent asking to clear
    those tasks, and cleared them. On Claude Code, a marker in the agent's final
    reply was not read. Markers now count only in the newest assistant message
    or a tool result.
30. A lock timeout in `~/.autorun/task-lifecycle.config.json` that was a string,
    zero, negative, or infinite turned the Stop gate off. Such a value now falls
    back to the default.
31. The session-start task summary listed only in-progress and pending tasks, so
    a delegation waiting for you to verify it showed only as "and 1 more". It
    now names every blocking task, and a returned delegation says to verify the
    results.
32. Bug-workaround keys in `autorun.config.json` accepted only `true` or
    `false`; the documented `"always"`, `"never"`, `"auto"`, and version ranges
    were dropped without a word. They now load, and the installer honors them
    too: `"never"` for the CLAUDE.md workaround keeps the block out.
33. Gemini CLI started an autorun hook process after every model response, and
    Gemini CLI and Qwen Code at every session end, for events autorun does
    nothing with. autorun no longer subscribes to them.
34. `autorun --no-bootstrap` wrote its flag inside the quoted script path in
    Claude Code's `hooks.json`, so every hook failed to start and every tool
    call was blocked. The flag now goes after the path, and
    `autorun --enable-bootstrap` restores the shipped command.
35. `autorun --update` compared your version with the newest release but
    installed the default branch, moving PyPI installs onto unreleased code. It
    now installs the reported release: its PyPI version for a PyPI install, its
    release tag for a git install.
36. With a wheel install (`uv tool install autorun-ai`), Antigravity hooks ran
    `autorun --cli ... --event <name>`, which `autorun` rejected with "invalid
    choice", so they failed. `--event` is now accepted, and a misspelled flag
    such as `--codex-hook-sorce` is now an error instead of being ignored.
    `AUTORUN_UPDATE_METHOD` now sets `--update-method`.
37. `autorun file allow`, `justify`, and `search` printed success but changed
    nothing, because they wrote a policy the file gate never reads. They now
    write the session's policy (choose one with `--session`). While hooks go
    through the autorun daemon, they exit 1 and name the slash command to run in
    the session. `--global` now says there is no global policy.
38. `autorun --uninstall --custom-harness ...` ignored the custom harness and
    left everything the matching install put there. autorun now refuses at
    install a custom harness named after a built-in such as `gemini`; before,
    every later uninstall failed on it.
39. Uninstalling the retired `pdf-extractor` package with pip from autorun's own
    environment also deleted `extract-pdfs`, which autorun now provides. autorun
    now leaves that package installed and reports the command to remove it, as
    the uv route already did.
40. `autorun --install --tool` from a wheel inside a uv tool environment failed
    before installing anything.
41. With a wheel install of autorun,
    `autorun --install --codex-hook-source plugin` set up a Codex plugin hook
    that ran without autorun's dependencies.
42. Antigravity's post-install check treated "No plugins are installed." as
    proof that `ar` was registered, because "ar" is inside "are".
43. A `hook_wrapper_timeouts_seconds` value in `autorun.config.json` changed how
    long autorun planned to wait, but the hook still gave up at the built-in
    time and cut requests short. The hook now uses the configured value.
44. With a wheel install, Antigravity received no output from `/ar` commands and
    none of the messages autorun adds to a prompt or model turn: the message was
    converted to Antigravity's format twice, and the second pass dropped it.
45. Block suggestions were built from the whole line, so
    `cd /tmp && rm -rf build` suggested `trash /tmp && rm build`. They now use
    only the blocked command's own arguments.
46. With `/ar:file justify`, Claude Code, Codex, and the Gemini family refused
    every new file whatever justification the agent wrote, because autorun read
    it only from the field Pi sends. On Pi, the example justification in
    autorun's own message counted as the agent's.
47. Guards added or changed under `default_integrations` in
    `autorun.config.json` were ignored; the shipped table always applied.
48. `/ar:no regex:terraform\s+destroy` stored `terraforms+destroy`, so nothing
    was blocked, and an invalid or catastrophically slow regex was stored and
    then matched as plain text. autorun now keeps backslashes and refuses a bad
    regex when you add the rule.
49. File guards, such as `/ar:no secrets.env` and the version-bump manifest
    guards, missed paths containing a space or Windows backslashes.
50. Project rule files (`.claude/autorun.*.local.md`) applied only when the
    daemon happened to start in that project, and then to every session. Rules
    now come from the session's project, then `~/.claude/`. README.md also named
    `~/.claude/hookify.*.local.md`, which was never read.
51. A prompt that began with one of autorun's internal command names ran that
    command: "stop using sed and use the Edit tool instead" stopped autorun, and
    "activate the venv" started it.
52. Autorun parsed `5m`, `3`, and `perm` five ways: `/ar:ok rm 5min` allowed
    `rm 5min`, and `/ar:cache ok for 5m` ignored "for". One grammar now rejects
    unknown words.
53. On Codex, `ar:task resume` followed by more text in the same prompt was
    refused, and `ar:cache off` read the next sentence as a duration. Commands
    now take their arguments from their own line.
54. `/ar:cache global ok` reported success while the cache gate kept blocking,
    and giving `/ar:cache off 1h` twice left the cache gate off for good once
    the hour ended.
55. `/ar:task pause Let's discuss the release` failed with "No closing
    quotation".
56. `/ar:no format` stored the advice for `rm`, because "rm" is inside "format".
57. Commands inside `bash -c`, `sh -c`, `eval`, a heredoc fed to a shell, or
    `find -exec` skipped the conditions some guards check:
    `bash -c 'git restore notes.txt'` ran on a file with unsaved changes.
    autorun now judges them like the bare command.
58. On `rm a && rm -rf b`, the "Use instead" suggestion named `a`. It now comes
    from the command the rule matched, inside wrappers too.
59. "ar 2 tests fail on main, why?" opened autorun's help. Only `ar` alone now
    does.
60. `extract-pdfs` on a folder exited 0 even when every PDF failed. It now exits
    1 when any PDF fails and lists each failure.
61. `extract-pdfs` replaced a `.md` file you wrote that had its output's name
    (always for a single PDF, and with `--no-resume` for a folder). It now keeps
    your file as `<name>.md.~1~`, numbered so no earlier copy is replaced.
62. When a session started, plan export could take another session's plan in the
    same project: accepting a plan with "clear context" exported or archived
    other sessions' plans, and a new, resumed, or compacted session archived
    plans still being written, its own included. Recovery now takes only the
    cleared session's plans and leaves alone any plan whose session is still
    running.
63. Asking about a tmux session that did not exist created it, so listing
    windows could leave empty sessions behind; creating a session on purpose
    could report success without creating it.
64. When the daemon failed during a permission request in Qwen Code (or Claude
    Code or Codex set up to send one), autorun's deny was in a shape the tool
    ignores, so the usual permission prompt appeared instead. The deny now uses
    the tool's own format on every path.
65. In Pi and Prime Agent with `AUTORUN_DISABLE=1`, task results told you to
    restart the daemon; they now say autorun is disabled.
66. Under concurrent load, one slow session could make unrelated sessions see
    `daemon_dispatch_contained` and restart advice, causing repeated restarts.
    Reads no longer take write transactions, slow-call containment is scoped to
    its session, overload messages distinguish a busy daemon from an unreachable
    one, and restart refuses to replace a recently started daemon that answers
    its health probe.
67. Codex blocked wrapped reads (`rtk cat f`, `env LC_ALL=C head f`) and
    recommended a "shell file inspection tool" with a `file_path=` parameter
    that Codex does not have. rc4 permits `cat`, `head`, `tail` (including
    `tail -f`), `grep`, and `echo >` on every harness, and blocks `find` only
    when it deletes or writes files. Codex's messages for the remaining `sed`
    and `awk` guards name tools it has: `apply_patch`, `rg -n`, and `sed -n`.
68. `awk` filtering a pipe, such as `ls -l | awk '{print $5}'`, was blocked.
    Simple filters on a pipe are now allowed, as `cat`, `grep`, and `find` are:
    printing fields and strings, an `NR` or field condition, a column sum, and
    `!seen[$0]++`. Other `awk` programs stay blocked, because awk can run
    commands, read and write files, and load code in ways the guard cannot see.
69. For `rm -rf "$tmp"` the `rm` guard suggested `trash '$tmp'`, which names a
    file literally called `$tmp`; it now suggests `trash "$tmp"`. Suggestions
    also keep `~` and `~/` paths expandable, keep an operand after `--`, and
    keep a literal `'$(...)'` quoted so it cannot run. The `git stash`
    suggestions for `git reset --hard`, `git checkout`, and `git restore` no
    longer copy the blocked command's arguments into the stash message, where a
    `$(...)` would have run; file-specific suggestions still keep the file
    operand.
70. A subagent's tool call could receive its parent session's "CANNOT STOP" task
    list, which it could not act on and which the parent never saw. The list now
    waits for the parent's next tool call.
71. `run0`, `runuser`, and `setpriv` were not recognized as wrappers, so
    `run0 rm -rf x` and `run0 git push --force` passed the guards that block the
    same command run directly. autorun now treats them like `sudo`.
72. The `sed` guard missed in-place edits whose `-i` was not the first option,
    such as `sed -E -i 's/a/b/' f` and `sed 's/a/b/' -i f`. It now reads every
    option.
73. When an event's handlers ran past their 2-3 s budget on a loaded machine,
    the daemon told waiting sessions it had stalled and should be restarted,
    though those handlers were still finishing. A handler now counts as stuck
    only `daemon_dispatch_stall_grace_seconds` (default 30) past its budget. A
    session whose previous handler for that event is still overdue is told the
    daemon is busy, not to restart, and does not start a second handler.
74. On the direct hook path, a request the daemon accepted but never answered
    reported "autorun CLI timed out" with no next step. The hook now first
    applies autorun's local fallback decision; when it still has to block, it
    advises retrying once, then running `autorun --restart-daemon`. A connection
    the daemon closed while restarting now says to retry; a malformed answer
    still says retrying will not help.
75. On Windows, a hook payload containing characters such as `ā`, `の`, or `с` in
    a command or path crashed the hook before any guard ran, and the harness
    treated the crash as a non-blocking error, so the command ran; `é` arrived
    garbled. Python read piped input in the Windows code page while harnesses
    send UTF-8. autorun now reads hook input as UTF-8 on every system, and its
    hook wrapper and CLI talk to each other in UTF-8.
76. When autorun could not be imported, or `AUTORUN_DISABLE` was set, the hook
    wrapper picked the harness from environment variables alone. A Claude Code
    session started from a Codex terminal (with `CODEX_THREAD_ID` inherited)
    then got Codex's deny at exit 0, which Claude Code ignores, so the tool ran.
    The wrapper now reads the harness from the hook's payload first, as the main
    path does.
77. The hook wrapper and the autorun package could name different harnesses for
    the same hook: the wrapper checked ForgeCode and OpenCode variables before
    Pi's, and only it ignored `GEMINI_PROJECT_DIR` beside `CLAUDE_PROJECT_DIR`.
    Both now use the platform registry's order and one rule: a `*_PROJECT_DIR`
    variable names no harness while `CLAUDE_PROJECT_DIR` is set, since Gemini
    CLI sets that as an alias of its own. A transcript under `.claude/` now
    identifies Claude Code before any inherited variable does.
78. When the hook wrapper could not reach autorun on a non-tool event (a timeout
    or a missing install), Codex, Pi, Prime Agent, OpenCode, and Antigravity
    users saw nothing, the same as a hook with nothing to say. The wrapper now
    reports it in the field each harness shows. Qwen's Stop and SubagentStop
    no-op is now `{}`, the only reply its Stop schema keeps.
79. On Windows with `HOME` set to something other than the user profile (a
    mapped `H:\` drive is common), `autorun --install` wrote into `HOME` while
    Claude Code, Gemini CLI, and the autorun daemon read the profile folder, so
    the install looked successful and did nothing. The installer now uses the
    same home as Python's `Path.home()` and Node's `os.homedir()`: `HOME` on
    Linux and macOS, `USERPROFILE` on Windows.
80. On Windows, Gemini CLI runs hook commands in PowerShell, which printed
    autorun's POSIX-quoted hook command as a string instead of running it, so no
    Gemini CLI hook ran. `autorun --install` now writes the Gemini CLI, Qwen
    Code, and Antigravity hook commands in PowerShell form
    (`& 'C:\path\python.exe' 'arg'`). Qwen Code also needs the shell selection
    in item 93; Antigravity's Windows shell remains unverified. Claude Code
    keeps the POSIX form that Git Bash runs. Codex's separate Windows command is
    item 96.
81. On Windows a virtual environment keeps its interpreter in
    `.venv\Scripts\python.exe`, but `hooks/hooks.json`, the hook wrapper, and
    `autorun --restart-daemon` looked only in `.venv/bin`. Each Claude Code hook
    then paid a `uv run` start, and the daemon restarted under whichever Python
    ran the command. All three now check both locations.
82. On Windows, a user rule's `when:` command ran in `cmd.exe`, and on Debian
    and Ubuntu in `dash`, so a predicate such as `test -f package.json` or
    `[[ ... ]]` failed and the rule never applied. `when:` commands now run in
    bash: Git for Windows' bash on Windows, then the `bash` on `PATH`. Without
    any bash they run in the system shell as before.
83. On Windows, writing autorun's state or the daemon's port file failed with
    "Access is denied" whenever another process had the file open, such as a
    hook reading the port. autorun now retries the rename for up to one second,
    the bound pip uses for the same error.
84. On Windows, autorun's JSON, `uv`, `git` and `autorun --install` reads used
    the system code page (usually cp1252), garbling paths (`ā`) or stopping
    background dependency installs. Autorun now reads every text file and child
    process as UTF-8.
85. On Windows, Python lacks Unix sockets, and the daemon's `127.0.0.1` accepted
    any local process's requests, including other users' `/ar:ok`. Each start
    now writes a random `daemon.token` beside `daemon.port` and accepts only
    connections that send it first, including autorun's wrapper, client and Pi,
    Prime and OpenCode bridges. On macOS and Linux, owner-only `~/.autorun` Unix
    sockets remain unchanged.
86. A hook reported the process that started it as its harness. Where a harness
    runs hooks through a shell that stays alive only for the hook (PowerShell
    for Gemini CLI on Windows, Git Bash for Claude Code, `sh -c` for the Gemini
    family elsewhere), that was the shell, so plan export took a running session
    for an ended one and could recover its plan into another session. autorun
    now walks past launcher shells to the harness.
87. Qwen Code never ran autorun's subagent check: its hooks are translated from
    the Gemini CLI template, which has no `SubagentStop`, although Qwen fires it
    and lets a hook block a subagent from finishing. Qwen now subscribes to
    `SubagentStop` with the same handler as `Stop`.
88. Codex's registry entry did not list `SubagentStop`, which autorun registers
    on Codex and Codex fires, so the two records of what Codex sends disagreed.
    The entry now lists it, and a test fails when the installer registers an
    event the registry does not.
89. When the daemon's reply to an event other than a tool call was not JSON, the
    client printed it to stdout unchanged. Gemini CLI, Qwen Code, and
    Antigravity read hook stdout as JSON and reported a hook error. The client
    now logs that reply and answers as if the daemon had nothing to say.
90. `/ar:cache status` reported the harness that started the daemon, so a Codex
    session sharing Claude Code's daemon saw `cli: claude`. It now reports the
    calling session's harness.
91. On Windows, `autorun --restart-daemon` now requests authenticated IPC
    shutdown before terminate and kill, avoiding leftover port, token and PID
    files. On POSIX, it sends ownership-checked graceful SIGTERM first, then
    requests IPC shutdown if signalling is denied or shutdown times out.
92. With `core.symlinks=false` (Git stores symlinks as text files, common on
    Windows), the source distribution and wheel left out `pdf_extraction`, so
    `extract-pdfs` could not import. This included git and local-path installs,
    which build the wheel without an sdist. Both builds now read the link target
    from that file and copy the package, and refuse to stage into the source
    tree.
93. On Windows, Qwen Code ran autorun's PowerShell hook command through
    `cmd.exe` or Git Bash, so the hook failed. Generated Qwen hook entries,
    including those for custom Qwen flavors, now select PowerShell explicitly.
94. A hook started through `uv run` reported the short-lived `uv` process as its
    harness, and on Windows the venv's `python.exe` redirector as well. After
    the hook exited, plan recovery treated the running session as ended. autorun
    now walks past both to the owning harness.
95. On Windows, a `claude`, `gemini`, or `qwen` registration command could fail
    with `FileNotFoundError` when the CLI was installed through npm, which
    provides a `.cmd` shim. autorun now resolves the command on `PATH` before
    running it.
96. On Windows, Codex runs a hook's `commandWindows` through `cmd.exe /C`,
    falling back to `command`, but autorun wrote only the POSIX `command`. The
    user hooks file and the bundled plugin now both include `commandWindows`,
    which runs PowerShell with an encoded script so `cmd.exe` cannot reinterpret
    path quoting. The bundled plugin's POSIX command now reads
    `"$CLAUDE_PLUGIN_ROOT"`, which Codex exports, so a plugin root with spaces
    or apostrophes survives.
97. Installing from a source checkout left Claude's cached hooks running
    whatever the cache's `.venv` already held, such as a stale editable install
    that followed checkout edits. Installation now puts a non-editable copy of
    the checkout in that `.venv`, built from staged inputs so no build artifacts
    land in the checkout, and points the cached hook commands at its interpreter
    with Python path overrides cleared. It skips reinstall only when the
    receipt's source fingerprint, schema, and non-editable mode match, the venv
    was not created or repaired in this run, and its interpreter imports autorun
    from inside the venv. Existing managed files are kept; a foreign interpreter
    or a cache directory that is a symlink is refused. Wheel installs still run
    hooks from the tool's own non-editable interpreter.
98. autorun ignored install settings in `autorun.config.json`
    (`codex_hook_source`, `skill_placement`, `shared_skills_bridge`,
    `hook_python`): the file applied only keys the runtime declares, so every
    install setting fell back to its default. `autorun --update` and the hook
    bootstrap reinstall with no flags, so a choice made with a flag was reverted
    by the next update. The installer now reads those keys from the file, below
    flags and `AUTORUN_*` variables. An invalid value uses the default, and an
    absent file changes nothing.
99. Stop treated every open dependency and delegated task as work the current
    agent could do, and timer-based delegation expiry could return live work to
    pending. Stop now separates actionable work from waiting work, and ends a
    delegation only on a matching completion, process-liveness, or task update
    signal.
100. A task waiting for a user decision either blocked Stop indefinitely or
     required a global pause. The `awaiting-user` status now stores the decision
     and the previous status, survives Pi reprojection and downgrade, and is
     restored by a newer user prompt or an explicit task update.
101. Forks and side conversations could receive a parent's task list without a
     durable ownership boundary. A fork now inherits only task ids that existed
     when it was created. It enforces tasks it creates itself, and an inherited
     task becomes its responsibility only after it updates that task.
102. Rolling state authority back from SQLite to JSON omitted task rows stored
     only in SQLite. `autorun --state-rollback` now exports the current task
     rows to JSON before changing the backend.
103. Qwen and Antigravity could lose autorun notices on an allowed Stop, because
     their response fields differ from Claude's. Qwen now uses `systemMessage`,
     and Antigravity keeps deferred notices through its own output.
104. OpenCode's bridge missed prompt, Stop, and compaction enforcement, and
     could classify a frame with no origin as user input. It now handles those
     routes, treats lookup failures and frames with no origin as automation, and
     bounds its cache of session-parent lookups.
105. Prime 0.10 rejected autorun's Pi extension package as incompatible.
     Installation now detects that runtime and installs supported guidance and
     skills without claiming hook enforcement.
106. A forced same-version Claude registration could withdraw the active cache,
     replace its version tree or `.venv`, and lose edited files. Refresh now
     updates proven payloads in place, records ownership in `.autorun-owned`,
     backs up files detected as edited or unproven when selection runs, recovers
     interrupted refreshes, and leaves harness-owned metadata alone. Highlights
     item 9 lists the limits that remain.
107. `autorun task gc` rejected SQLite state, and the JSON path could accept a
     negative TTL or require a session identity in a plain terminal. With
     SQLite, it now archives before deleting expired whole sessions, protects
     unfinished sessions and the identifiable current session, and refuses a
     negative TTL, non-default patterns, and `--no-archive`.
108. The Claude cache-parent lock could wait forever while another installer ran
     pip. Its timeout now resolves from the command line, the environment,
     `autorun.config.json`, then a 600-second default. Values must be greater
     than zero and at most 86400 seconds; an invalid value gets an error naming
     the key, the rejected value, and the accepted range instead of silently
     using the default. The installer prints the cache path while waiting and,
     on timeout, names the lock, the elapsed time, and the wait-and-rerun
     action.
109. Uninstall left every proven file when a cache version also contained an
     edited or unproven file, then treated the preserved tree as a failure. It
     now removes hash-proven unchanged payload and autorun metadata from regular
     version directories, keeps edited and unproven files, and keeps `.venv`
     while the version tree remains. It reports symlinked and Windows
     reparse-point versions without traversing them, and keeps and reports
     manifest files beneath a replaced linked directory. `.autorun-install.lock`
     and its parent directories remain after install, refresh, and uninstall so
     concurrent installers keep one lock authority. I/O failures still fail.
110. Two installs that reached daemon restart together could leave one install
     exiting 1 because the other held the restart lock. Each install now records
     the validated daemon record before waiting and keeps a healthy daemon only
     if that record changed while it waited, which shows the other installer
     replaced it. It replaces an unchanged or unproven daemon whatever its age,
     source mtimes, or clock changes. A remaining failure reports its reason and
     tells you to wait and rerun.
111. A second identical plain install printed no Claude cache result. It now
     prints an ok line naming the cache directory as already current.
112. A forced cache refresh that created backups and then failed in a later
     runtime step left those backup paths out of the failure output. It now
     reports every backup it created on success and on failure.
113. A session whose handler had just timed out could start a second handler
     when the daemon was busy, because the handler's deadline was recorded after
     it was scheduled, later than the deadline the request gave up on. The
     handler now carries the request's own deadline, so the session's next
     request is turned away until the hung handler ends.
114. `autorun --install --force` from a source checkout failed for Claude with a
     `_PublicationRefused` error (`directory blocks file src/pdf_extraction`),
     exited 1, and skipped the daemon restart, whenever Claude's own
     `plugin install` or `plugin update` had copied the plugin into the cache.
     Claude copies the contents of a symlink that points outside the plugin
     instead of keeping the symlink, and autorun expected the symlink. autorun
     now accepts and writes that copied form, so the forced install succeeds
     with no backups of those files, and a cache where an earlier build wrote
     the symlink is converted on the next install.
115. A command typed as the reply to a task waiting on you did nothing. When a
     task was marked `AUTORUN_TASK_AWAITING_USER` for push approval and you
     answered with `/ar:ok 'git push'`, autorun reported only that the task was
     no longer waiting and recorded no allow, so the push stayed blocked until
     you typed the command a second time. The command now runs on the first
     prompt and its reply carries the notice. This affected every `/ar:` command
     on every harness with task tools.
116. On Pi, Prime Agent before 0.10, and OpenCode, a tool call was allowed when
     the daemon was unreachable and the fallback hook process crashed or was
     killed before printing anything, because the bridge read empty output as no
     objection. Empty output now goes to the overload-policy screen instead
     (`critical-guards` denies a command that names a guarded command, `block`
     denies every call, `allow` permits all).
117. When many sessions started at the same moment, their session-start hooks
     could time out in the daemon. One start cost about 11 ms of daemon CPU, so
     300 at once needed more than the 2-second limit. Session start now reads
     its bookkeeping without taking the database write lock, and a hook reuses
     one database connection instead of opening one per state access. A start
     now costs about 3 ms of daemon CPU and a tool-call check about 1.7 ms, down
     from 2.5 ms.
118. The hook client put no time limit on connecting to the daemon, so a slow
     connection could hold a hook past its deadline. Connecting, sending, and
     closing now share the hook's deadline. A tool call that runs out of time
     while a daemon restart is in progress now follows `overload_policy` and,
     when blocked, says to wait and retry rather than restart the daemon.
119. A tool call being checked at the moment the daemon shut down could be
     allowed without a decision: the daemon answered the unfinished check with
     an empty reply, which every harness reads as no objection. This showed on
     Python 3.10 and 3.11, where a restart cancels requests still in flight. An
     unfinished check is now blocked with a message to retry in a few seconds.
120. The command guards missed a dangerous command inside shell syntax the
     parser cannot read: a `case` statement, a C-style `for ((...))` loop, an
     `if [[ ... ]]; then` block, or `coproc`. `case $x in a) rm -rf x;; esac`
     and `for ((i=0;i<3;i++)); do git reset --hard; done` ran unchecked. The
     guards now find the command after the shell keyword or case pattern, and
     inside `$(...)` and backticks there. Text in single quotes is still treated
     as data.
121. Three more places a guarded command could hide. A `$(...)` or backtick
     substitution in the body of a heredoc with an unquoted delimiter runs, and
     was not checked; it is now, and a heredoc with a quoted delimiter is still
     treated as text. A shell nested more than 3 levels deep (repeated `sh -c`
     wrappers, four or more) was allowed without being read; it is now blocked,
     with a message to run the inner command directly.
     `sed -e 's/a/b/;d' -i file` was allowed because the `;` inside the script
     hid `-i`; the guard now reads the arguments as the shell passes them.
122. If autorun could not read or write its session state while checking a tool
     call, for example on a state lock timeout, the call could go through with
     only a notice. Such a call now follows `overload_policy` (item 125) instead
     of going through. Reads count too: a timeout while reading the `/ar:no`
     block list used to count as an empty list. A notice added to a finished
     decision no longer replaces the decision's other fields. When the cause is
     a busy state lock, the message says to retry shortly, not to restart the
     daemon.
123. More ways to write a guarded command past the guards, each now blocked:
     `env -S 'cmd'`; a command name in `$'...'` or `$"..."` quotes; `<(cmd)` or
     `>(cmd)` beside `$((...))`; a redirection before the name using a named
     descriptor (`{fd}>f cmd`) or a substitution (`>$(echo f) cmd`); a shell
     given two heredocs, where the shell runs the last and the guard read the
     first; `{rm,-rf,dir}`; and the script passed to `script -c`,
     `flock FILE -c`, `parallel`, or `busybox sh -c`. autorun still cannot check
     by name a command whose name comes from a variable or substitution
     (`"$PYTHON" x.py`, `x=rm; $x -rf dir`), because it cannot know the value,
     or text that `printf` builds with a width or precision and pipes to a shell
     (`printf '%10s' 'cmd' | sh`).
124. Further forms now blocked: a shell whose heredoc is followed by a
     descriptor copy or move (`sh <<'EOF' <&0`, `sh 3<<'EOF' 0<&3-`); `env -S`
     with env's own `\_` separator; a redirection glued to the name in a command
     bash cannot parse statically (`env rm>/dev/null -rf dir`); a guarded
     command after `parallel -j 2`, `chrt -r 5`, `taskset -c 0`,
     `flock -w 1 FILE`, or `script -a FILE`, where the option's value was taken
     for the command; and `git -c alias.x='!cmd' x`. `parallel --dry-run` only
     prints and stays allowed.
125. When autorun is busy, unreachable, or unable to read state, the default
     `overload_policy=critical-guards` lets non-shell tools and ordinary shell
     calls proceed with a notice, so `git status`, `npm run format`, and
     `git commit -m "fix"` run. A full local guard match still denies the call.
     If the full check cannot finish, autorun denies a command, with
     wait-and-retry guidance, only when it names a guarded command as a separate
     word of letters (quotes and backslashes removed first) or uses `$'...'`,
     `eval`, `printf`, `base64`, `xxd`, or process substitution. `find`, `sed`,
     `tmutil`, and shells running scripts count only in a destructive form:
     `find -delete` or `find` writing a file, `sed -i`, a `tmutil` verb that
     alters backups (`tmutil thinlocalsnapshots`), or a script that also runs
     `curl` or `wget`; so `find . -name x` and `bash build.sh` proceed.
     `git clean`, `git add`, and `git rebase` count with a blocked option, alone
     or in a cluster (`-df`, `--force`, `-uA`, `-qi`). A command that could run
     more than 3 scripts inside one another (shells handed a script,
     `find -exec`, git `alias.`, `$(...)` inside `$(...)`) counts too; four
     `bash x.sh` lines do not. While degraded, `/ar:no` rules, `/ar:ok` grants,
     the file policy, and task and plan gating are not checked. `block` denies
     every tool-gate call and `allow` permits every call without guards;
     `plugins/autorun/TROUBLESHOOTING.md` has the full rules. Do not restart the
     daemon under load. A session started before the upgrade keeps the previous
     answers, and until the daemon restarts on this release (`autorun --install`
     restarts it) a busy daemon still blocks tool calls as 1.0.0rc3 did. On
     Linux, a hook that never got past a busy daemon's full listen backlog now
     reconnects within its time budget instead of reporting that the daemon took
     the request and did not answer.
126. Shell command arguments now accept mixed and nested lists, rendered as
     shell-quoted argument vectors. Empty command values no longer hide the next
     command key. Conflicting native input envelopes are checked separately, and
     any guarded command is denied. Only registered shell tools and tools whose
     final name segment is a recognized shell execution name are shell tools; an
     input key such as `command`, `cmd`, or `CommandLine` alone never makes an
     editor or debugger a shell tool.
127. Google Antigravity ran none of autorun's hooks. The installed `hooks.json`
     wrapped `SessionStart` in a `matcher` group, which Antigravity accepts only
     for `PreToolUse` and `PostToolUse`, so Antigravity rejected the whole file
     (`invalid hook "autorun": command hook must specify 'command'`). No guard,
     command, or stop hook ran, and `/ar:ok` reached the model unanswered.
     `SessionStart`, `PreInvocation`, and `Stop` are now flat handler lists, as
     Antigravity's hooks documentation requires, and the install test checks the
     shape of every event.
128. Google Antigravity sessions received none of autorun's guidance, because
     the install wrote no rules file for it, so the model never saw the override
     commands or the guardrails. `autorun --install` now adds a marked block to
     `~/.gemini/config/AGENTS.md`, one of Antigravity's documented global rules
     files, and keeps any text already there. `autorun --uninstall` removes only
     that block.


### For contributors

1. `installer/fs.py:decide` publishes into an existing directory that has no
   ownership marker and no entries, and reports `adopting empty directory`.
   `test_install_fs.py` covers it, including that an empty directory reached
   through a symlink stays kept and that uninstall is unchanged.
2. `installer/orchestrate.py:perform` asks `steps.switches_for` again after
   registration, for each harness whose config directory was missing before it
   (`qwen extensions install` creates `~/.qwen`). A harness whose directory
   already existed still gets its switch before registration, so autorun creates
   a file such as `~/.codex/config.toml` and uninstall still removes it.
   `test_install_steps.py` covers both and forbids creating a harness directory
   for the switch alone.
3. Single owners define locks (`ipc.daemon_flock_path`,
   `ipc.daemon_restart_lock_path`), tool-gate events and payload detection
   (platform registry), `hook_entry.py`'s no-op (`_unhandled_response`),
   workarounds (`config.workaround_applies`, including installer), Codex events
   (`steps._CODEX_EVENTS`), link ownership (`fs._link_is_ours`), collisions
   (`fs._collisions`), default PDF order (`BACKEND_REGISTRY`), statuses
   (`task_status.STATUS_POLICY`), `/ar:ok` and `/ar:no` grammar
   (`plugins._parse_pattern`), scopes (`scoped_allow.parse_scope_tokens`),
   env-toggled guards (`config.ENV_TOGGLED_GUARDS`), process matching
   (`tmux_utils.is_named_process`) and uv's directory
   (`installer.discovery.uv_tool_root`). Tests pin `hooks/hook_entry.py`'s
   stdlib copies. The removed `main.py` held unused copies of the pattern
   parser, regex check, matcher, and justification test; the tests exercised
   those copies, not the live guard.
4. `hooks/hook_entry.py:main` now runs `try_cli`; it carried an inline copy, so
   the tests of `try_cli` tested code no hook ran. Both of its paths send the
   launching process's id as `_pid`, and the three detection cases
   `test_multi_platform_detection.py` pinned as strict xfails now pass.
5. `config.detect_cli_type` no longer reads the generic `session_id` key as a
   Gemini CLI payload, and `python_check.check_python_version` returns False on
   Python 3.0 to 3.9, as it already did on Python 2.
6. `EventContext.harness_pid` carries the hook payload's `_pid` (the process
   that launched the hook) from the daemon and `run_direct`; plan export records
   it on each pending plan. `execute_tmux_command` never creates a session
   (`ensure_session_exists` is the one creator) and keeps a caller's `-t`. When
   an integration's `when` predicate rejects one of its patterns, the next
   pattern is still checked, so a user rule file with several patterns and a
   `when` can now block more often, never less. `pdf_to_txt`'s unused
   `remove_empty` parameter is gone, and its options after `resume` are
   keyword-only.
7. Antigravity's PascalCase tool-argument names moved from a
   `cli_type == "antigravity"` branch in `core.normalize_hook_payload` to
   `Platform.tool_input_aliases`. `test_bridge_timeout_order.py` pins the
   JavaScript bridge's 5 s timer above the hook wrapper and daemon-response
   timeouts in `CONFIG` for Pi, Prime Agent, and OpenCode.
8. Windows CI runs tests it used to skip. `audit-skill.sh` runs under Git for
   Windows bash (`platforms.posix_shell`) and uses Python 3 as `python3` or
   `python`, skipping a candidate that cannot run it, such as an inactive
   Windows Store alias. The Pi bridge tests' stub daemon listens on loopback TCP
   (`daemon.port`, `daemon.token`) where AF_UNIX is missing.
   `conftest.minimal_env` keeps `SYSTEMROOT`; without it `import asyncio` fails
   on Windows with WinError 10106. The release-artifacts job runs on Windows and
   Ubuntu, `.gitattributes` keeps `*.sh` and `*.md` at LF in Windows checkouts,
   and the tmux detection test runs its inside-tmux branch in CI.
9. `test_windows_hook_launch.py` writes each harness's hook through its install
   route, then runs the command the way that harness does: Claude Code's (Git)
   Bash, Codex's shell or `cmd.exe /C`, and Gemini CLI's and Qwen Code's
   PowerShell or bash, each cited to its source. The Windows CI job runs the
   Windows launchers. Antigravity is listed as unverified: neither its
   documentation nor any public source states how it starts a hook on Windows.
10. Pytest now redirects `HOME`, `USERPROFILE`, and Pi's config directory before
    importing autorun, and clears inherited overrides: harness relocation,
    detection, session, version, task-tool, and autorun runtime variables, the
    Claude project alias, and uv's project, tool, and Python paths. Explicit E2E
    controls and the shared uv cache remain, and clearing the environment inside
    a test keeps the redirected homes. The documented shell sandbox starts with
    `env -i`, so a live session's `CODEX_HOME` or other override cannot escape
    it. Daemon tracking reads a worker's birth-validated PID record instead of
    claiming every process that appeared during a global scan; a recorded PID
    with a different runtime is spared, and an unreadable environment requires a
    current matching record. Installer fixtures for Pi, Prime Agent, and
    OpenCode reuse the worker's runtime instead of shared `/tmp` directories.
    The socket-path guard counts encoded bytes, including non-ASCII paths.
    Multiprocess tests use loopback manager proxies, so a long scratch path
    cannot block the lock assertions, and shut each manager down afterward. IPC
    and lifecycle fixtures keep their tokens, cleanup, and stand-in artifacts
    private.
11. `test_simulated_300_sessions.py` runs in the default suite: up to 300
    session identities start together against one sandboxed daemon over TCP and
    a Unix socket, through the real client forwarder and production deadlines,
    with no harness or model call. It checks guard decisions, per-session state
    and tasks, exact counters, resource recovery, and a restart during a burst.
    Its deadlines are wall-clock, so the burst skips beside other xdist workers
    and on a host loaded past its core count; CI runs it serially on every
    operating system. The burst size is the smaller of two measurements: the
    count at which starts cost 40% of the start deadline in CPU, and the count a
    60-session wall-clock probe supports, never below 60 or above 300. A
    separate check in the module requires 300 session starts to cost less CPU
    than the `SessionStart` deadline. `RELEASING.md` describes both beside the
    opt-in `scripts/load_gate.py` benchmark.
12. On the JSON state backend, a full disk while clearing an expired task pause
    failed the tool call with a raw `OSError`. autorun now reports a state error
    and enforces tasks normally. Loading a session's stored state also no longer
    replaces a newer in-memory value of the same field.
13. The daemon ignored a `/ar:task pause` or resume written by another process
    (the hook's fallback when the daemon is unreachable, or a second daemon
    during a restart) until its cached value aged out. It now reads the pause
    from disk.
14. After a state write failed with a `sqlite3` or `OSError` error, the daemon
    kept returning a field's default instead of its saved value. It now reports
    a state error and reads the saved value again.
15. Every tool call wrote a staleness flag to disk even when it was already
    clear, and each write queued behind other sessions' writes. autorun now
    writes the flag only when it changes, and dropping a value held only in
    memory forces a re-read of the session's saved state only when that value
    hid a saved one.
16. Hooks that call the daemon directly from `hooks/hook_entry.py` sent no
    deadline, so the daemon could run a request after its hook had given up.
    They now send one.
17. The Pi, Prime Agent, and OpenCode bridges sent the daemon no deadline, so
    the daemon could finish a request those harnesses had stopped waiting for.
    Every sender now passes its deadline as wall-clock seconds, which the daemon
    converts to its own clock on arrival, because Node's and Python's monotonic
    clocks differ on macOS after sleep. The daemon ignores the deadline from an
    older release's hook wrapper and uses its own time budget.
18. A TCP connection that sent no valid token could make the daemon wait for a
    newline while buffering up to the 1 GiB request limit. Authentication now
    reads only the token and its terminating newline, rejects a mismatch, and
    closes incomplete or timed-out connections.
19. On Windows, starting the daemon failed with "Access is denied" if a client
    still had the old `daemon.token` open. Removing the token now uses the same
    bounded retry as replacing state and port files.
20. A stopping daemon kept alive by a worker thread ran its cleanup a second
    time at exit and deleted the port, token, and PID files of the daemon that
    had replaced it, leaving that daemon unreachable. Cleanup now runs only
    while the daemon holds its lifecycle lock, and removes the PID file before
    releasing it.
21. A `when:` command could run past its 2-second limit by up to 10 seconds per
    bash candidate, because finding bash had its own timeout, and on Windows a
    slow WSL launcher could outlast the hook. Finding bash and running the
    command now share one limit.
22. If a replacement daemon acquired `daemon.flock` during the old daemon's
    cleanup, the old daemon could unlink the replacement's lock file. Cleanup no
    longer unlinks that path after releasing the lock.
23. The task table's status constraint could reject a new task status, and a
    defensive layout repair could copy every task during daemon startup. Schema
    revision 3 removes status policy from the table definition, rewrites
    supported metadata in place, and uses a compatible fallback encoding when
    SQLite refuses the rewrite. The full rebuild is optional and offline only.
24. A restart while many sessions were active asked the loaded daemon's event
    loop to shut down before sending POSIX SIGTERM, so stopping the old daemon
    took longer and more hook calls missed their 5-second deadline. POSIX
    restarts now send the ownership-checked graceful signal first and use IPC
    only if signalling is denied or shutdown times out. Windows still uses IPC
    first, because terminate there cannot run the daemon's cleanup.
25. One PostToolUse hook read task-pause state from storage three times while
    checking task reminders. Each hook now reads it once and reuses the value
    until the same hook changes the pause state.

## [1.0.0rc3] - 2026-10-06

Coding agents have started shipping without their task tools by default, and
autorun's task gates could then deny every tool call until the agent made a
task call it had no way to make. This hit Claude Code on current models, Qwen
Code, Gemini CLI, Codex, and Pi or Prime Agent subagents without task tools. The
gates now enforce only where autorun can tell the session has the tool, and
`autorun --install` turns the tools back on where the agent has a setting for
it. 1.0.0rc2 reached TestPyPI but was never released, so its changes ship here.

### Upgrading from 1.0.0rc1

`autorun --install` republishes the hooks and extensions each harness loads,
restarts the autorun daemon, and turns on the task tools of Claude Code, Qwen
Code and Codex through one setting each, unless you set them yourself (see
Changed).
`autorun --status` then lists each setting as `current`, or as
`kept your setting` when the value is yours. Upgrading the package without it
leaves every harness on 1.0.0rc1. For a Claude Code marketplace-only install,
the setting to add is `"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"` in the `env` object
of `~/.claude/settings.json` (create `env` if it is missing). If your Qwen or
Codex settings file cannot be parsed (for example, a settings file with
comments), the install leaves it alone and its output names the setting to add.
Task state, configuration, and `/ar` commands carry over unchanged.

Whether autorun enforces task tracking after the upgrade:

1. Claude Code: yes, once `autorun --install` has set
   `CLAUDE_CODE_ENABLE_TODO_TOOLS`. Without it, yes from a session's first task
   call, which only sessions on older models can make.
2. Qwen Code: yes while `tools.todoWrite.enabled` is `true`, or from a session's
   first `todo_write` call.
3. Gemini CLI: from a session's first `write_todos` call.
4. Codex: no. autorun records Codex checklists but never requires them.
5. Pi and Prime Agent: yes, in any session that has the task tools.
6. OpenCode: yes, as in 1.0.0rc1; its `todowrite` tool is built in.
7. ForgeCode: no. It has no task tools to track.

### Changed

1. Claude Code: `autorun --install` adds `CLAUDE_CODE_ENABLE_TODO_TOOLS=1` to
   the `env` object in `~/.claude/settings.json`. Claude Code 2.1.268 and later
   offer TaskCreate and the other task tools only to older models without it. A
   value you already set is kept, and `autorun --uninstall` removes only the one
   autorun added. To keep the tools off, set it to `"0"`; deleting the line does
   not opt out, because the next install adds it back. Claude Code versions
   before 2.1.268 ignore the setting. A session that starts without task
   tracking enforced is told so.
2. Qwen Code: `autorun --install` sets `tools.todoWrite.enabled` to `true` in
   `~/.qwen/settings.json`, keeping a value you set, because Qwen Code 0.24.0 and later
   register `todo_write` only with it, and autorun now counts `todo_write` as
   task progress. autorun enforces Qwen task tracking only while that setting
   is `true` or the session has made a task call; set it to `false` to keep the
   tool off. A settings file that cannot be parsed, such as one with comments,
   is left untouched, and the install output names the setting to add.
3. Gemini CLI 0.36.0 and later give the default model no `write_todos`, so
   autorun requires it only once the session has called it.
4. Codex: `autorun --install` sets `[tools.update_plan] enabled = true` in
   `~/.codex/config.toml`, keeping your comments and layout, because Codex
   0.152.0 and later leave `update_plan` off without it. autorun no longer asks
   for or requires `update_plan` calls: Plan mode rejects the tool even when it
   is on, and Codex hooks cannot tell, so a required call could leave every
   following tool call denied. autorun still records the checklists an agent
   keeps, and its stage completion markers and destructive-command guards
   still apply.
5. The instructions behind `/ar:plannew` and the other plan commands tell the
   agent to use task tools only when the session has them. They previously said
   Pi's task tools were always present.
6. When autorun blocks a stop, it now tells an agent that believes a task
   cannot be done to re-check that first, and that discarding the task with a
   stated reason is then allowed. Agents had looped on such tasks, reading the
   instructions as "only completed tasks may be cleared".

### Fixed

1. A Pi or Prime Agent subagent without `TaskCreate` or `TaskUpdate` is no
   longer blocked. The task gates required one of those calls, so every tool
   call after that was denied. The gates now skip a session that lacks the tool
   they would require, with or without the daemon running.
2. Clearing a Codex checklist now clears autorun's record of it. An
   `update_plan` call with an empty list was ignored, so autorun kept the old
   tasks.
3. A subagent that has finished is no longer told to keep working. autorun sent
   it the instructions for continuing through its stages while the parent
   session was already waiting for its result.
4. Pi's `TaskCreate` needs only a subject. It required `description` and
   `activeForm`, models often left them out, and the call failed without
   creating a task.
5. Plan commands keep the text typed after them. `/ar:pn add a login page` could
   produce plan instructions without "add a login page". The same applied to
   `/ar:pr`, `/ar:pu`, `/ar:pp`, and their long names such as `/ar:plannew`.
6. `autorun --status` no longer lists `would merge ~/.codex/hooks.json` right
   after an install. A hooks file that needs no change now reads `current`.
7. With `AUTORUN_HOME` set, the hook debug log and the backups
   `autorun --install --force` makes now go there. They went to `~/.autorun`,
   where recovery from an interrupted install did not look for the backups.
8. `autorun --uninstall` removes the `autorun` marketplace entry it added to
   Claude Code's settings when you uninstall every autorun plugin. It stayed
   behind before; a partial uninstall still keeps it for the other plugins.
9. The Pi, Prime Agent and OpenCode extensions no longer exit right after
   allowing a tool call while the autorun daemon is unreachable.
10. The first hook after the autorun daemon stops no longer runs out of time
    on Windows. On every platform it started one duplicate daemon every tenth
    of a second while the first was still loading; on a Windows CI runner cold
    starts measured 1.3 to 3.3 seconds against a 4-second budget and now take
    0.6 to 1.2.
11. When a Qwen Code or Gemini CLI hook runs out of time, it now says
    `[autorun] autorun CLI timed out after 4s` instead of silently letting the
    agent continue, as Claude Code's already did.
12. A hook that runs without the daemon (while it starts, or with
    `AUTORUN_USE_DAEMON=0`) takes about a third less time: the shell-command
    parser now loads only when a shell command needs checking.
13. autorun no longer drops a session setting (such as whether autorun is
    active) when several hooks write state at once. The write gave up after
    half a second instead of using the rest of the hook's time.
14. On Qwen Code, Gemini CLI and OpenCode, autorun's stop and reminder
    messages name the agent's own list tool (`todo_write`, `write_todos`,
    `todowrite`) and ask for the full list. They named per-task calls such as
    `tracker_update_task(id="X", ...)`, which those agents do not have by
    default, so a blocked stop could ask for an action the agent could not
    take.
15. `autorun --status` no longer hangs for two minutes and then reports a
    healthy hook as `FAIL hook command` when run from a script, CI job or an
    agent's shell tool. Its hook check waited for input that never came.
16. `autorun --install` lists every harness registration it made, such as
    `ok   claude: claude plugin install ar@autorun`. A successful Claude Code
    plugin install printed nothing, and a repeat install printed "merged" for
    a Codex hooks file it had not changed.
17. When a skill is not updated because a copy autorun does not own is in the
    way, the install prints that directory's full path and how to take
    autorun's copy instead. It named only the skill.
18. A Claude Code session that switches with `/model` is no longer held to
    task tracking by task calls the earlier model made, which kept a model
    without task tools blocked. Tracking resumes once the new model makes a
    task call, or at once when `CLAUDE_CODE_ENABLE_TODO_TOOLS` is set.
19. A Qwen Code `settings.json` with comments is read the way Qwen Code reads
    it, so `tools.todoWrite.enabled` set there counts.
20. `autorun --install` stops with an error naming the file when a
    `settings.json`, `hooks.json`, `AGENTS.md` or `CLAUDE.md` it edits is a
    symlink to a missing file; it had created the missing file wherever the
    link pointed. Uninstall skips such a file and removes everything else, and
    an uninstall from a linked memory file that held only autorun's section
    keeps the link.
21. `autorun --install` keeps the indentation, line endings, final newline and
    `\u` escaping of the settings files it edits, and `autorun --uninstall`
    leaves an empty `env` or `[tools]` you already had. Each edit had
    reformatted the whole file with two-space indents and LF endings, and
    uninstall removed those empty sections. JSON arrays written on one line
    inside an indented file are still spread over several.
22. Claude Code hooks from a PyPI install now run in the Claude desktop app
    and anywhere else uv's tool directory (`~/.local/bin`) is not on PATH.
    They ran `autorun --cli claude` through PATH, failed with "command not
    found" before autorun could log anything, and so enforced nothing there.
    1.0.0rc1 had the same defect. `autorun --install` now writes the full path.
23. On Windows, the Claude Code hooks autorun installs from a source checkout
    no longer break the hooks file. The plugin's path was pasted into it
    unescaped, and its backslashes made the file invalid JSON.

### For contributors

1. The release-consistency scans skip nested checkouts (any directory with its
   own `.git`), so a `git worktree` under `.claude/worktrees/` no longer fails
   them.
2. The TestPyPI rehearsal installs the uploaded wheel and sdist by exact URL
   after matching their SHA-256 digests to the build. The 1.0.0rc2 rehearsal
   failed because `uv` resolved 1.0.0rc1 from PyPI instead.
3. Pi bridge tests run under Bun and fall back to Node; CI pins the Bun version.
4. `scripts/release_notes.py` generates `docs/releases/<version>.md` from the
   release's CHANGELOG section and checks that section's structure.
5. RELEASING.md tags with `--cleanup=verbatim` so the annotation keeps the
   notes' headings, rehearses the sdist as well as the wheel, requires the
   release date to be the tag day, and rehearses the upgrade from the previous
   release in a scratch home.
6. The suite no longer writes the developer's real `~/.autorun` or leaves
   daemons and temporary directories behind, and it fails the run if it creates
   `~/.autorun`. Tests clear the environment with
   `isolated_environ.isolation_only()`.
7. Gate tests state whether the session has its task tools
   (`tests/task_tool_evidence.py`); they had assumed every Claude session has
   TaskCreate. The switch variables are cleared at startup, so a run inside an
   agent session gives the same results.
8. Release dates are New York calendar days.
   `scripts/release_notes.py --today` prints the day wherever the releaser is;
   RELEASING.md uses it in place of `date +%F` and tags under
   `TZ=America/New_York`.
9. The test suite finds and stops test daemons on Windows too; before, every
   daemon a Windows test started outlived the suite.
10. The release-artifact tests reuse uv's cache instead of downloading every
    dependency into a new one: the full suite runs in about 40 seconds on 12
    workers instead of five minutes, and those tests no longer time out under
    load.

## [1.0.0rc1] - 2026-08-23

### Fixed

- **Retiring a superseded distribution no longer deletes the `autorun` and
  `extract-pdfs` commands.** `uv tool uninstall` removes console scripts by name
  across the one shared uv bin directory, so retiring an old name took the copy
  the current distribution provides. With `autorun-ai` installed, `uv tool
  uninstall autorun` reported "Uninstalled 3 executables: autorun,
  autorun-install, extract-pdfs". The install-time sweep now keeps any
  uv-installed distribution whose script is one of autorun's own, and prints the
  command that reclaims its disk. The pip route still sweeps, since a
  pip-installed package owns its own environment. No published release carried
  the defect; `autorun-ai` is the first.

- **The TestPyPI rehearsal publishes instead of reporting success and
  skipping.** `publish.yml` skips its `test` job on a `workflow_dispatch` run
  and lets `build` through with `always()`. A skipped job propagates down the
  whole `needs` graph rather than only to its direct dependents, so
  `publish-testpypi` (which carried no condition of its own) was skipped along
  with `test` while the run still concluded `success`. The rehearsal exists to
  exercise trusted publishing before the permanent write to the real index, and
  it uploaded nothing: a green run proving only that nothing had been
  attempted. Both publishing jobs now name the result they require instead of
  inheriting one, and `test_publishing_jobs_state_their_own_precondition` fails
  on any job that reaches an index behind an inherited gate.

- **A config file that names one thing no longer erases the rest.** The user
  config tier overlaid a file's value by assignment, so for the settings that
  hold a dict, naming one key replaced every other key. Two of those dicts make
  that severe. `default_integrations` is the safety-guard table, so a file
  adding a single integration of the user's own silently removed all 48 shipped
  guards (`rm`, `dd if=`, `fdisk`, `bfg` among them) and nothing reported it; a
  disarmed autorun is indistinguishable from a working one until something is
  already gone. The two per-harness timeout dicts failed the opposite way: a
  file naming `gemini` left `CONFIG[key]["claude"]` raising `KeyError` for
  every harness including `gemini`, and because that failure denies on a
  tool-gate event, a plausible config file blocked every tool on every harness.
  Dict settings are now merged onto their declared defaults, so omission means
  "no opinion" instead of "delete", while naming a key still overrides that key
  outright. Per-harness lookups additionally resolve through one helper that
  falls back to a declared value rather than indexing and raising.

- **An unresponsive harness CLI costs one timeout, not one per command.** The
  removal path runs with "never stop at a failure" so that withdrawing from a
  harness that no longer has the plugin is not an error, and a timeout arrived
  as an ordinary failure. An install on a machine whose `codex` binary answered
  nothing (not even `codex --version`) therefore spent four consecutive
  120-second timeouts on four `codex plugin remove` calls, eight minutes that
  told the user nothing the first failure had not. `Outcome` now distinguishes
  a timeout from a failure, and the commands that were skipped are named rather
  than dropped silently. This is the behavior `registration.py`'s own docstring
  already promised.

- **A daemon restart no longer makes Pi block every command.** The shared
  JavaScript bridge fell back to spawning `hooks/hook_entry.py` whenever the
  daemon was unreachable, then ran `JSON.parse` over its stdout. An allow
  writes nothing and exits 0 (silence is how the hook protocol spells "no
  decision") so `JSON.parse("")` threw and the catch denied the tool with
  "[autorun] hook entry returned an invalid response". Every restart, install
  or crash therefore turned into a wall of blocks. Empty stdout is now a
  non-decision; output that is present but unparseable still blocks, and a
  silent exit 2 still denies so the issue
  [#4669](https://github.com/anthropics/claude-code/issues/4669) workaround's
  stderr-only reason is not lost. One fix covers Pi, Prime and OpenCode, which
  share the bridge.

- **A blocked session is told an exit it can actually take.** When the daemon
  could not evaluate a permission gate, the deny said to run `autorun
  --restart-daemon` and retry: a Bash call the same gate was blocking, and a
  retry for a state that does not clear by waiting. The reason now names
  `AUTORUN_DISABLE=1`, the one exit that does not require a tool call.
  `hooks/hook_entry.py` already had this guidance; the client path, which is
  the one a state-backend failure actually takes, had its own copy that never
  received it. A test pins the two equal.
- **A full disk no longer switches every hook off.** `Handler.handleError`
  writes a traceback to `stderr` by default, and Claude Code discards the
  response of any hook that writes to stderr, so an out-of-space log write
  silently disabled command blocking, file policies and task enforcement while
  the session still looked healthy. All logging now goes through one
  exhaustion-tolerant handler; a spec check fails the build if a raw
  `RotatingFileHandler` is constructed anywhere in `src/` or `hooks/`. It found
  a third call site whose own comment already promised no stderr handler.
- **A storage failure says what to do about it.** SQLite reports a full disk, a
  missing directory and a permission problem with overlapping wording, so
  "unable to open database file" was not actionable. The message now names the
  plausible causes and states that recovery is automatic. Nothing latches, and
  the restart a reader would otherwise reach for is itself a blocked tool call.
- **Bug-workaround flags resolve through one grammar.** Four hand-written
  copies existed and two had drifted: one decided applicability with a
  hardcoded `cli_type == "claude"` instead of asking the platform registry, and
  one lowercased without stripping, so ` always ` worked for two flags and not
  the third. The same fix closed a second site that gated the deferred
  task-tool instruction by name.
- **Recovery messages name paths that exist.** `core.py` pointed at
  `plugins/autorun/scripts/restart_daemon.py`, which has never existed and
  which an installed user has no checkout to run anyway. A spec check now
  AST-walks every string in `src/` and `hooks/` and fails on a repo-relative
  path that does not resolve.
- **Orphaned SQLite stage sidecars are swept.** A `-wal`/`-shm` pair whose
  staged database is gone proved nothing and no later run recognized it,
  because each migration picks a fresh generation suffix. A failed migration's
  stage is still kept as evidence.

### Added

- **Bug-workaround flags accept harness version ranges** (`>=2.1.233,<2.2`),
  compared with `packaging` and resolved per invocation, since different
  harness builds run concurrently on one machine. A range only ever narrows an
  affected platform; an unknown version keeps the previous behavior and a
  malformed range falls through like a typo, so neither can silently disable a
  workaround.
- `log_file_max_bytes` and `log_file_backup_count` in CONFIG, replacing two
  duplicated copies of the same literals.
- `AUTORUN_HARNESS_VERSION` tells autorun which harness build it is running
  under, which is what makes version-ranged workarounds usable. Automatic
  detection is declared per harness in the platform registry and is empty for
  every harness today: Claude Code publishes no version in its environment or
  hook payload, and the SDK version that is present reports a different
  component. An unknown version keeps the pre-range behavior rather than
  guessing from a number that merely looks related.

### Changed

- `session_manager.state_directory` is the one place that decides where session
  state lives. Four modules each re-derived it, two with character-identical
  code, so the production default was stated in four places and the test
  isolation depended on each of them honoring the same variable. The default is
  unchanged: relocating it is a daemon-quiesced migration, not an edit. The
  same sweep fixed a diagnostic that told users to `chown ~/.claude/sessions/`
  even when the failing directory was somewhere else.
- A version range written into a CONFIG entry now means what the same value
  means in the environment. CONFIG was only tested for truthiness, so a range
  there silently stayed on for every version.
- Settings resolve **CLI parameter > environment variable > config file >
  default**. The file tier is new: an optional `autorun.config.json` under
  `AUTORUN_HOME` is overlaid onto the defaults at import, so it reaches every
  setting at once rather than wherever a call site remembered to consult it. An
  absent file (the normal case) changes nothing. An unknown key or a mismatched
  type is declined rather than accepted, because a typo that silently became a
  setting would make `autorun --status` report a value nothing reads, and an
  unreadable file leaves the defaults alone rather than stopping autorun from
  starting.

### Changed

- Upstream issue references carry full URLs. autorun integrates with several
  projects whose issue numbers are sequential and overlapping, so a bare
  `#80305` identified nothing; a spec check now requires any file naming an
  issue number to resolve it.
- The advisory-state sweep stops at the first live entry instead of scanning
  every entry on every write. Advisory writes happen on the hook path, so the
  cost of one write no longer grows with how many entries the daemon holds.

- **An interrupted install no longer deletes a file or link it moved aside.**
  Recovery from a killed publication put the staged copy back when the target
  was gone, and parked it under `~/.autorun/installer/backups/` when the target
  had been recreated, but only for a directory, because the parker copied with
  `copytree`. A regular file or a symlink was deleted with the abandoned stage
  instead. Antigravity's `import_manifest.json`, which lists every plugin the
  user has imported, reaches that path through the native-CLI rollback.
- **A tree written at the target while an install was copying is kept.**
  Ownership was decided before the source copy, which for a real skills bundle
  takes seconds, and anything the user wrote at the target during that window
  was renamed into the staging directory and deleted with it. The target is now
  renamed aside first and identified afterwards, so a replacement is parked
  rather than discarded. The same change removes the window between
  `withdraw_link`'s final ownership check and its removal: the link is renamed
  out of the way and judged there, then restored or parked if it turns out not
  to be autorun's.
- **`/ar:ok <pattern> <count>` counts concurrent commands correctly.** The
  remaining-use count was read, decremented, and only then written inside the
  state lock, so two commands arriving together both read the same value and
  both were allowed. One use admitted two commands. The read, the validity
  check, and the decrement now happen in one locked transaction, and a call
  that loses the race falls through to the block rules. The parallel-invocation
  grace window for a single command is unchanged.
- **`git checkout <file>` is judged in the session's repository.** The
  backward-compatible `_checkout_targets_file_with_changes` predicate, which a
  user's own integration file may name, tested `os.path.exists` against the
  daemon's own working directory rather than the session's, compared the first
  argument against the literal `git` so `/usr/bin/git` and `git.exe` slipped
  past, and split the command string so only its first segment was examined.
  All three allowed a destructive checkout. It now delegates to the hardened
  parser the shipped rules already use.
- **An editable install on a network share resolves its own source.**
  `pip install -e \\server\share\autorun` records `file://server/share/autorun`,
  and the decoder discarded the URL authority, producing a local path on the
  wrong machine. The host is preserved; an empty authority and `localhost` still
  mean the local filesystem.

- **A nested test run no longer kills the outer run's private tmux server.**
  `conftest.py` gives the suite a private tmux server and reuses an inherited
  socket so one run never starts a dozen servers, but its teardown ran
  `kill-server` on that socket whether it had created the server or inherited
  it. A pytest process spawned by a test therefore destroyed the server its
  parent was still using: the outer run reported `server exited unexpectedly`
  or `no server running on <socket>`, windows created moments earlier were
  gone, and `send_keys` returned False. Three tmux workflow tests failed this
  way in roughly two of every five full parallel runs. Only the process that
  created the socket now tears the server down, and it also removes the socket
  file, which `kill-server` leaves behind whenever no server was listening.

### Changed

- **`plugins/autorun/Makefile` runs the documented commands.** Its test targets
  called `run_tests.py`, which `.gitignore` excludes and which was never
  committed, so they failed in any fresh clone; `install-deps` requested a `dev`
  extra that no longer exists, which pip reports as a warning and an exit code
  of zero, so `make ci` installed nothing and said nothing. Every target is now
  a thin alias over the `uv` commands CI and the release checklist already use,
  including CI's exact marker selection and its two `ruff` passes.
- **Every `uv run` in `RELEASING.md` passes `--locked`.** The rule that a
  candidate is validated against the graph `uv.lock` commits applied to CI
  alone, so a maintainer's pre-flight (the full suite, the artifact build, the
  benchmark, the post-install cache check) could resolve a different graph. One
  test now enforces it on the workflow and the runbook together.
- **Which tests cost money is now a query, not a file name.** Seven test
  modules each re-derived
  `os.environ.get("AUTORUN_ENABLE_TESTS_THAT_COST_REAL_MONEY", "0") == "1"`, so
  a paid test could be added with no gate and nothing would notice, and the
  only evidence that none had run was the absence of skip lines in a log. File
  names were no help in either direction: most tests in
  `test_*_e2e_real_money.py` are free local hook subprocesses, and paid tests
  also live in `test_claude_e2e.py`, `test_demo.py`,
  `test_gemini_before_tool_hooks.py` and `test_gemini_e2e_improved.py`.
  `tests/e2e_support.py:requires_real_money` is now the single gate and applies
  a registered `real_money` marker, so
  `pytest -m real_money --collect-only` lists the 26 billable tests by name and
  `pytest -m "not real_money"` proves a run collected none of them.
  `tests/test_real_money_gate.py` fails the build if a second copy of the gate
  appears.

### Added

- **Native Pi integration.** Pi installs an owned extension under
  `~/.pi/agent/extensions/ar/` with in-process tool vetoes, display-only
  commands, attributed continuation messages, bounded transcript projection,
  session lifecycle hooks, compaction events, and daemon-backed `TaskCreate`,
  `TaskUpdate`, and `TaskList` tools. Python remains the policy, task,
  persistence, ordering, and Stop-enforcement owner.
- **Prime Agent support as a Pi variant.** `prime-agent` (PrimeIntellect's
  build of the Pi coding agent) installs the same extension under
  `~/.prime/agent/extensions/ar/` with its own `cliType: "prime"` identity,
  `--cli prime` hook fallback, and `~/.prime/agent/AGENTS.md` guidance block.
  One template, one installer step, and one wire protocol serve both
  harnesses; `--prime` selects it alone.
- **Day units in scope durations.** `/ar:ok`, `/ar:globalok`, `/ar:cache`, and
  `/ar:task pause` durations accept `d` alongside `h`, `m`, and `s` (for
  example `2d` or `1d12h`) through the one shared `parse_duration` grammar. A
  zero count (`/ar:ok rm 0`, `/ar:cache ok 0`) is rejected with an error
  instead of granting an allow that could never activate.
- **OpenCode todo state enters the task lifecycle.** The OpenCode plugin
  forwards `todo.updated` events as `todowrite` receipts, so OpenCode's native
  todo list is mirrored into autorun's task status with its own ids and content;
  `cancelled` maps to `deleted`, an empty list clears only OpenCode-sourced
  records, and explicit task records are untouched.
- **Pi `TaskGet` and atomic `TaskUpdate` batches.** Pi and Prime gain a
  `TaskGet` tool, and `TaskUpdate` accepts a `taskUpdates` array applied in one
  lifecycle transaction with per-task confirmations.
- **Sequential Pi and Prime task ids, minted by the daemon.** `TaskCreate` in
  the Pi-family extension asks the daemon for the session's next id
  (`task_next_id_v1`, one above every numeric id recorded, never reused), so
  ids read `1`, `2`, `3` in tool results, `TaskList`, and
  `TaskUpdate(taskId=…)` (the same shape Claude Code's task tools use) instead
  of a 35-character `pi-<uuid>` string per call. When no daemon answers, the
  extension falls back to a `<cli>-<random>` id that the receipt then confirms
  or flags. `TaskList` and `/ar:task` list tasks in creation order rather than
  id-string order, so `10` no longer sorts before `9`.
- **Semantic XML regions in every shipped skill.** All 17 plugin skills, the
  Codex `$ar` catalog skill, the pdf-extractor skill, and the repo-internal
  maintainer skill wrap each major section in balanced, descriptive tags
  (`<purpose>`, `<requirements>`, `<workflow>`, `<output_contract>`, ...),
  Markdown inside and code in fences. `ai-skill-builder` 1.3.0 states the rule
  as SKILL-REQ004, `scripts/audit-skill.sh` fails a body with no region, an
  unbalanced tag, or a `## ` heading outside every region, its scaffolder and
  template emit regions, and `tests/test_skill_docs.py` gates every shipped
  SKILL.md on the same rules. `ai-skill-builder` also absorbs the standalone
  `engineer-agent-skills` package (P0 requirements SKILL-REQ001–013, the
  portable-standard vs runtime-extension matrix, claim audit, and per-host
  validation receipt in `references/portability-and-claim-audit.md`).

### Fixed

- **A counted allow is no longer spent twice by one command.** autorun runs
  twice for a single Bash command (its own hook, and the `rtk hook claude`
  entry that spawns another autorun) which is why grants carry the
  `session:tool:command` fingerprint of the call that consumed them. That
  fingerprint was recorded only on the use that reached zero, so at any higher
  count both invocations took the ordinary path and each decremented: `/ar:ok
  rm 3` bought one command, then a second, then blocked, and `/ar:ok rm 2`
  bought one. Every counted call is stamped now, and a repeat of the stamped
  call inside the grace window refreshes the stamp without decrementing; the
  rule `ScopedGrant.claim_once` already applied. A different command arriving
  in the same window still costs its own use. `/ar:cache ok N` grants are
  counted through the same code and were affected identically.
- **Five wrapper spellings no longer hide the command they wrap.** The
  transparent-wrapper grammar recorded the wrong arity for several options, and
  every mistake pointed the same way: the child command vanished and the guard
  allowed it. `sudo -k <command>` was treated as the credential-only form and
  discarded, though sudo documents that with a command it runs the command;
  `sudo -D <dir>` and `sudo -R <dir>` did not consume their directory, so the
  directory was read as the command; `chroot --skip-chdir` (which takes no
  value) swallowed NEWROOT; `env --block-signal`, `--default-signal` and
  `--ignore-signal` are documented with a bracketed value, so consuming the
  next word ate the command; and `env -a <name>` did not consume its value.
  Each option's arity now matches the tool that owns it.
- **The remaining predicates ask about the session's directory too.**
  `_has_uncommitted_changes` (registered under two names for user integration
  files) kept its pre-v4 body after its sibling became an alias: `git diff
  --quiet` with no directory, no scrubbed environment, and every error read as
  "no changes". It reported on whatever directory the daemon was started in,
  and a staged-only edit did not count as uncommitted work. It delegates to
  `_repo_differs_from_head` now, like `_has_unstaged_changes` already did. A
  user-written bash `when:` (`test -f package.json`) also ran in that same
  shared directory; it runs in the session's.
- **`git stash drop` is judged against the session's repository.** The guard
  that asks whether a stash exists ran `git stash list` in the hook process's
  own working directory, and the daemon serves every session on this machine
  from one process, started wherever it was started. So it answered for a
  repository the user was not in, both ways: a drop went through in a session
  whose stash was full because that other directory had none, and was blocked
  in a session with nothing to lose because it did. The first of those destroys
  work with no way back. It reads `ctx.cwd` now, with the same scrubbed
  environment and work-tree probe `_file_differs_from_ref` uses, and a probe
  that cannot answer blocks rather than permits; the rule the Time Machine
  predicate beside it already followed.
- **A Windows executable suffix no longer bypasses every command block.**
  `rm.exe -rf …`, `git.exe push` and `git.cmd checkout` matched no pattern,
  because the command name was read from argv[0] literally. That is the real
  filename on a platform this project tests in CI, so any block could be walked
  past by spelling it out. The one basename helper now takes off `.exe`,
  `.com`, `.bat` and `.cmd`, and splits on both path separators.
  `os.path.basename` splits backslashes only when it is itself running on
  Windows, and the hook parses the same command strings everywhere. The
  destructive-git and read-command predicates share that helper now instead of
  keeping their own copy.
- **An in-place `sed` is caught after the first `sed` and inside `sh -c`.**
  `_sed_modifies_files` asked for one segment's tokens, so
  `sed -n '1,20p' README.md && sed -i 's/old/new/g' README.md` was judged by
  the read-only invocation and the edit ran; `sh -c "sed -i …"`, whose argv[0]
  is the shell, was not seen at all. It now reads every command the way the
  Time Machine predicate beside it already did, which also recurses into shell
  bodies.
- **A destructive checkout or restore is caught wherever it sits in the line.**
  Both predicates read one segment (the first whose git subcommand is
  `checkout` or `restore`) and let it answer for the whole command. So `git
  checkout -- clean.py && git checkout -- dirty.py` was judged entirely by the
  file that had nothing to lose, and the write that discarded `dirty.py` ran
  unchallenged. The same shape hid behind a leading `git checkout -b` and a
  leading `git restore --staged`. Separately, `git restore` decided
  staged-versus-worktree by scanning the whole command string for the flag, so
  a `--staged` in an unrelated `echo` disarmed it. Every checkout and restore
  segment is judged now, and the restore flags are read from the restore's own
  tokens.
- **A git reached by absolute path no longer bypasses the checkout guard.**
  `command_matches_pattern` matched `/usr/bin/git checkout` by basename, so the
  pattern fired, but the predicate deciding whether the write would discard
  uncommitted changes compared the raw token, answered "nothing would be lost",
  and let the overwrite through. It compares the basename now, like every other
  layer.
- **Creating a branch is no longer blocked as a destructive checkout.** The
  `git reset --hard` block recommends `git checkout -b backup/<stamp>-wip` to
  save the work first, and a dirty repository is exactly the state that
  produces that block, so the recommended recovery was blocked too, with a
  message about discarding changes. `git checkout -b` and `--orphan` create a
  branch at the current commit and cannot overwrite working-tree content; git
  aborts rather than write over a local change. Both are allowed now. `-B`,
  which moves an existing branch ref, and `-f`, which really does overwrite,
  are unchanged.
- **A user-authored shared skill no longer produces a duplicate listing.**
  When `~/.agents/skills/<name>` holds the user's own loadable skill, the
  installer previously published autorun's same-named skill natively (for
  example into `~/.pi/agent/skills/`), so harnesses that read both routes
  listed the name twice. The native fallback now runs only when the blocked
  name would otherwise reach the harness by no route at all; the withheld
  copy is reported as a preserved conflict, and reinstalling retires
  previously published duplicates.
- **A harness-targeted install no longer retires the shared skills other
  harnesses read.** `autorun --install --claude` (or an empty selection)
  claimed nothing under `~/.agents/skills` because Claude loads its skills from
  the plugin package, so the retirement sweep removed every autorun-owned tree
  there as "no longer shipped": the copies Codex, Qwen, Pi, Prime, ForgeCode,
  and OpenCode load. Every shipped skill is now claimed at the shared root on
  every install, and an empty selection sweeps nothing.
- **A tree installed before file hashes were recorded is no longer stuck.**
  Such a tree (owned marker, `files: []`) that had drifted from the source was
  reported as "you edited files we installed" naming every file, and no
  reinstall could refresh it, so harnesses reading `~/.agents/skills` loaded
  stale bodies indefinitely. A plain install now keeps it, names only the
  files that differ from what autorun ships, and says to rerun with
  `--force`; `--force` republishes it after copying the current tree to
  `~/.autorun/installer/backups/<name>-<stamp>/`. The same tree on a route
  autorun no longer uses (or under `--uninstall`) had the same problem with
  no way out; it is now kept with the same explanation and retired by
  `--force` after the same backup. A recorded user edit is still kept by
  every path.
- **Trees on Antigravity's old write root are decided at last.** Installs
  between 2026-07-09 and 2026-08-08 also materialized the bundle under
  `~/.gemini/antigravity-cli/plugins/<plugin>`; today's Antigravity entry
  keeps its config under `~/.gemini/config`, and the retirement sweep visited
  only current config roots, so those trees were never listed by status,
  never kept with a reason, and never retired. A harness now declares roots
  it used to write to (`Platform.retired_config_dirs`), the sweep reads them,
  and such trees follow the rule above: kept with the `--force`
  explanation by a plain install, retired with a backup by `--force`.
- **Antigravity no longer stays on the first bundle it imported.** Agy's
  import manifest names the plugin but no source path, so a copy under
  `~/.gemini/config/plugins/ar` was accepted as autorun's only while it
  matched the generated source byte for byte. Once the source changed, a copy
  made before autorun stamped its marker was skipped on every install without
  a message. The receipt plus autorun's own content in the copy (hook commands
  running its hook entry, or a copied skill carrying its marker) now proves
  ownership, so the copy is refreshed and stamped; a same-name plugin that
  fails that proof is reported as a failed install step naming the path.
- **pdf-extractor is staged for Gemini, Qwen, and Antigravity again.** The
  staging step required a `gemini_template/` directory; pdf-extractor has no
  hooks and keeps `gemini-extension.json` at its root, so since the installer
  rewrite it reached no Gemini-family harness and its earlier
  materializations were never refreshed. A root manifest now makes the plugin
  directory the template, and a hookless bundle gets no `hooks/` tree and no
  `hooks` manifest reference.
- **Status and dry run list each shared skill once.** The walk decided the
  same `~/.agents/skills/<name>` intent once per harness that reads the shared
  root (six lines per skill on a default install) and re-hashed the published
  tree each time; identical intents are now decided once per run.
- **Python 3.10 installs resolve again.** The lock selected onnxruntime
  1.24.3 for the `<3.11` fork (via markitdown → magika in the `pdf` extra),
  a version that ships no cp310 wheels; a workspace constraint now holds
  onnxruntime below 1.24 for Python 3.10.
- **Cross-process message-claim test carries a hook deadline.** Without one,
  the first contended store-lock attempt fails open by design and slow
  Windows runners saw two claim winners.
- **PyPI publishing through one distribution.** `autorun-ai` is the only
  published package: PyPI prohibits the bare name `autorun`, so the packaging
  name carries the `-ai` suffix while the command, the import package, the
  marketplace plugin and the `/ar:` prefix are all unchanged. PDF extraction
  ships inside it: `pdf_extraction` and the `extract-pdfs` script are always
  present, and every extraction backend is an optional extra, so
  `autorun-ai[pdf]` is the ordinary PDF install and nobody else downloads an
  extraction library. `pdf-extractor` remains a separate plugin in every
  harness (its own manifest, command, and skill) it is simply not a separate
  Python package. The remaining extras are `pdf-gpu`, `pdf-llm`,
  `pdf-progress`, and `pdf-all`. The `pdf` extra uses maintained `pypdf` under
  the compatible `pypdf2` backend id. marker-pdf is omitted because it pins
  Pillow below the patched release; docling is constrained off macOS while its
  model stack pins transformers 4.x. `autorun --install` retires the
  `autorun-pdf-extractor` and `pdf-extractor` distributions that earlier
  versions installed. A tag workflow runs the complete CI gate, publishes to
  TestPyPI, then enters the protected PyPI environment through OIDC.
- **Shared Pi/OpenCode daemon transport.** Both in-process adapters use the
  packaged bounded JSON client while retaining their native event and response
  shapes.
- **Agent memory install.** `autorun --install` writes a sentinel-delimited
  guidance block into each harness's memory file: `~/.claude/CLAUDE.md`,
  `~/.codex/AGENTS.md`, `<forge>/AGENTS.md`. Content is per-harness: the Claude
  block covers two measured failure modes (context-capacity claims made without
  measurement, and stop-gate denials) that would be false statements on Codex.
  Only autorun's own block is ever written or removed; surrounding user content
  is untouched. Disable with
  `AUTORUN_BUG_CLAUDE_CODE_NO_TOKEN_COUNT_FOR_HOOKS_BUG_54673_WORKAROUND_ENABLED=false`.
- **`--claude-agents-skills {link,copy,none}`.** Bridges skills authored in the
  shared `~/.agents/skills` directory into Claude Code, which reads only its own
  config-dir skills folder. Defaults to `none`, so no install silently rewrites
  a skills directory. Refuses outright when the target skills directory is
  itself a symlink, because Claude Code stops loading user skills in that layout
  ([anthropics/claude-code#38051](https://github.com/anthropics/claude-code/issues/38051)).
- **Health checks in `--status`.** Six probes for install states that
  previously produced no signal at all: guidance written where the harness will
  not read it (`~/.codex/AGENTS.override.md` shadowing), broken skill links, a
  skill reaching one harness by two paths, an orphaned sentinel slug, a stray
  top-level key that makes Codex drop every hook in the file, and artifacts
  left by an interrupted uninstall. Advisory only: it reports, it never
  repairs.
- **Configurable install locations.** `shared_agents_dir`,
  `shared_agents_skills_subdir`, `shared_agents_plugins_subdir` and
  `codex_plugin_source_dir` in CONFIG. Install and uninstall read the same keys,
  so relocating one moves both.

- **Each notes component has its own switch and destination.** Accepted and
  rejected plans are now described by one table, so `/ar:pe accepted off` and
  `/ar:pe accepted dir <path>` work exactly like their `rejected` counterparts,
  a bare `/ar:pe <component>` toggles it, and `/ar:pe` reports every component's
  state and destination. A component writes only when both plan export and that
  component are on. Adding a component is a table row rather than an edit to the
  parser, the status text, the config dataclass and the defaults.

### Fixed

- **Failed installer preflight remains write-free.** The supported `filelock`
  range stops below 3.29.5, whose changed macOS lock-file lifecycle leaves an
  empty `.autorun-install.lock` after malformed shared-file preflight. The
  installer does not unlink potentially live locks.
- **Retired Gemini CLI checks are optional in deterministic runs.** An
  unresponsive externally installed Gemini CLI now skips the free registration
  probe unless legacy paid tests were explicitly enabled; direct hook tests
  remain active.
- **Pi task receipts report authoritative state.** Mutation results now show
  the Python-confirmed status and subject, including normalized and
  ghost-protected transitions. Task lists use one bounded, dependency-aware
  snapshot, and active-branch replay removes only Pi-sourced records.
- **Concurrent Pi task operations preserve lifecycle state.** Threaded,
  overlapping daemon-client, and spawned-process tests cover same-session and
  different-session writes, working-directory changes, state-root isolation,
  persistence, Stop blocking, and Stop release.
- **Direct JSON hook processes retain their lock-acquisition budget under
  contention.** They poll the shared state lock every 5 ms instead of the
  `filelock` default of 50 ms. The 500 ms hook deadline is unchanged, but
  four/eight-writer reminder and message-delivery bursts no longer discard most
  of their budget between attempts under coverage load.
- **Source-checkout installs no longer publish test artifacts.** `.coverage*`,
  `coverage.xml`, `htmlcov`, and `.ruff_cache` are excluded from plugin trees,
  and `--install --force` bounds modified-file detail to ten names plus the
  omitted count.

- **A failed Claude registration no longer deletes the cached hook runtime.**
  The cache fallback introduced at `c09c3b2` ran whenever native registration
  failed, even when Claude's versioned cache already existed. Its atomic tree
  replacement intentionally omitted `.venv`, removing Claude's managed
  packages. Fallback now fills only an absent cache, checks existence while
  holding the cross-process publication lock, uses a non-replacing rename when
  racing Claude's native installer, and preserves a concurrently or previously
  populated cache verbatim.
- **A broken runtime no longer tells every attached session to retry forever.**
  When `import autorun` failed, `fail_closed_tool_gate` correctly denied every
  tool call, but its retry advice could never succeed. Bootstrap-in-flight is
  now the only recoverable state. Other failures keep denying every command and
  print an exact out-of-band command that installs this source into the hook's
  own interpreter. `AUTORUN_DISABLE=1`, read before any autorun import, remains
  the explicit human kill switch when work must continue before repair.
- **A cold start plus a response could overrun the hook wrapper on four of
  seven harnesses.** The two waits were separate constants, each checked
  against the wrapper budget and never checked as a sum: gemini, antigravity
  and qwen spent 0.8s starting the daemon plus 3.5s awaiting a reply against a
  4.0s wrapper, and opencode 0.8 + 4.0 against 4.5. The wrapper fires first, so
  the client's own bound is unreachable and the failure response explaining the
  timeout is never written. The room for a cold start is the wrapper minus the
  response (0.5s on gemini, 1.0s on Claude) so no single constant can serve
  every harness. `client_total_budget()` derives one deadline per harness and
  the client spends it across both phases, which makes the sum correct by
  construction. The retry cap becomes a recursion guard rather than the bound;
  at 8 attempts of 0.1s it ended every cold start at 0.8s with the remaining
  budget unspent, invisible where a daemon becomes reachable in a measured
  0.143s and not where interpreter startup is slower.
- **`can_prompt()` refused to prompt on a real terminal.** The Windows console
  probe treated any stream without a usable `fileno()` as non-interactive.
  `NUL`, which `subprocess.DEVNULL` supplies, always yields a real handle, so
  `GetConsoleMode` refusing it is authoritative; failing to obtain a handle at
  all is missing evidence and now leaves the `isatty()` answer standing. The
  probe moved to `windows_tty_is_a_console()` so it can be exercised off
  Windows. Inside `can_prompt` it sits behind a `sys.platform` guard, so every
  test of it passed vacuously everywhere except the one platform that ran it.
- **The CLI launcher crashed instead of printing repair instructions.**
  `autorun.py` prints its guidance when the package may not be importable, so
  it cannot reach `logging_utils.use_utf8_output()`. On a cp1252 console the
  emoji raised `UnicodeEncodeError` and the user received a traceback in place
  of the steps that would fix the install. Stdout and stderr are reconfigured
  with `errors="replace"` using only the standard library, so every glyph is
  kept and at worst one degrades.
- **A daemon that died during startup left no evidence.** Its stderr went to
  `DEVNULL`, so an import failure, a failed bind and a merely slow start all
  produced the same "failed to start after N attempts". Startup output now
  appends to the daemon log, and the connection error from the last attempt is
  carried into the failure.
- **Plan export did nothing on Windows.** `is_plan_file` tested the raw path
  for the literal `/.claude/plans/`, which a Windows path
  (`C:\Users\<user>\.claude\plans\<name>.md`) never contains, so no plan was
  ever tracked and export, recovery and the rejected-plan backup all skipped
  silently while reporting success.
- **Hooks took the slow path on every Windows event.** `get_autorun_bin`
  looked for `autorun` beside the interpreter and at `.venv/bin/autorun`; a
  Windows venv writes `.venv/Scripts/autorun.exe`, so all three plugin-local
  tiers missed and resolution fell through to the global binary, which the
  direct-daemon check refuses. Both layouts are now accepted on every platform.
- **The daemon never started on Windows.** The spawn string embedded the source
  directory in generated Python without escaping, so `C:\Users\...` made `\U`
  an invalid escape and the interpreter died before importing anything. Every
  hook then fell through to the CLI, which waited on the daemon it had just
  failed to start until the caller gave up, reported as `autorun CLI timed out
  after 5s`. The daemon was also spawned with `start_new_session` alone, which
  is POSIX-only, so even when it did start it was reaped with its parent.
- **The daemon fast path did not exist on Windows.** `try_daemon` returned
  immediately when `socket.AF_UNIX` was absent instead of using the loopback
  endpoint the daemon publishes there, so every event paid a second interpreter
  start.
- **The OpenCode shim could not reach the daemon on Windows.** It connected
  only over a Unix socket, and the installer substituted the socket and port
  paths into JavaScript string literals without escaping, so both were mangled
  by the backslashes in a Windows path.
- **`autorun task` prompted where it was told not to.** `sys.stdin.isatty()`
  is true for `NUL` on Windows, which is what `subprocess.DEVNULL` supplies, so
  a deliberately non-interactive run prompted and then died on EOF instead of
  printing its settings or refusing.
- **A durable checkpoint could undo another process's work.** The task-staleness
  counter was blind-set at one point while other processes advanced it through
  an atomic update, so a process that had crossed the reminder boundary and
  reset the counter was pushed back and the boundary was crossed twice. Three
  of eight concurrent processes emitted a reminder that must be emitted once.
- **`autorun` CLI subcommands crashed on a non-UTF-8 console.** Windows
  reported `'charmap' codec can't encode characters in position 0-1` instead of
  the command's own output, including refusals the user had asked for.
- **Concurrent first-run processes could fail to create the state database.**
  SQLite does not run the busy handler while taking the exclusive lock a
  journal-mode change needs, so a process losing that race was refused with
  "database is locked" even though `busy_timeout` was set.
- **`--uninstall` no longer leaves most of the install behind.** It now removes
  Gemini, Qwen and Antigravity extension directories (asking each harness CLI
  first, so its registry stays consistent), ForgeCode command files, plugin
  skills copied into the shared agents directory, guidance blocks, bridged
  skills, autorun's entry in the Codex personal marketplace and the plugin
  source it points at, and leftover `.autorun-install.lock` files. Every removal
  is gated on an ownership marker autorun writes at creation time, so a
  directory autorun did not create is never deleted, however it is named.
- **`--claude-agents-skills copy` was a one-way door.** Copies are real
  directories, indistinguishable from user-authored ones, so uninstall skipped
  them. They now carry the ownership marker.
- **`--uninstall pdf-extractor` deleted the shared plugin cache and the global
  `autorun` CLI.** Autorun-wide artifacts are now removed only on a full
  uninstall.
- **ForgeCode install destroyed user-authored `<base>/AGENTS.md`.** It used
  `shutil.copy2`; it now merges a sentinel block like every other harness.
  Idempotence tests could not catch this: overwriting with the same template
  yields identical bytes under the same source and toolchain.
- **A stray sentinel marker made memory installs grow the guidance file
  without bound** while leaving the block permanently un-strippable.
- **`AUTORUN_CODEX_*` environment variables overrode explicit CLI flags.**
  argparse supplied its own default, which was indistinguishable from a user's
  explicit choice.
- **`~/.codex/AGENTS.override.md` silently shadows autorun's guidance.** Install
  now warns instead of reporting success for a file Codex will not read.
- **The Stop-block message printed twice**, once from the hook response and once
  from the task-lifecycle echo.
- **Uninstall restarted the daemon it had just removed the code for.** It now
  stops it.
- **A check-then-publish race in `_ensure_codex_plugin_source`** let a
  user-authored directory appear between the ownership check and the write, and
  be replaced.

### Changed

- **Bug #4669 follows the bug-workaround policy.** The exit-2 deny workaround
  now has a bracketed removable block and a CONFIG key
  (`AUTORUN_BUG_CLAUDE_CODE_DENY_IGNORED_AT_EXIT_ZERO_BUG_4669_WORKAROUND_ENABLED`),
  so it can be disabled without an environment variable. `AUTORUN_EXIT2_WORKAROUND`
  and `--exit2-mode` keep working and take precedence. Applicability now comes
  from `Platform.has_exit2_workaround` rather than a hardcoded harness name.
- **Agent memory installs are declarative.** `Platform.memory_filename`,
  `memory_template` and `memory_sentinel_slug` drive one shared installer;
  adding a harness needs no installer code.
- **Uninstall metadata lives beside install metadata** on `Platform`
  (`extensions_subdir`, `uninstall_cmd`), so the two cannot drift.
- `TaskLifecycle.cli_status` / `cli_export` take `output_format=` instead of
  `format=`, which shadowed the builtin.

### Removed

- Dead symbols: `get_python_version_info`, `is_uv_environment`,
  `_verify_gemini_installation`, `ALL_TASK_TOOLS`, `CLAUDE_MODE_CYCLE`,
  `BOOTSTRAP_MSG`, and the unread `plan_acceptance_notify` CONFIG entry.

### Internal

- The Claude E2E module no longer labels regular network-free hook tests as
  real-money tests; paid `claude -p` cases remain explicitly opt-in inside the
  shared harness.
- CI's external actions are pinned to immutable commit SHAs. The release
  checklist gates one exact commit through all eleven jobs, a scratch-home
  marketplace install, immutable remote-tag recovery, and prerelease metadata
  verification.

- `staged_replacement`, an RAII context manager, replaced three copy-pasted
  lock/stage/rollback blocks and gained a `precondition` that runs inside the
  lock.
- `durable_io.atomic_write_text` for user-owned files that are
  read-modify-written rather than regenerated.
- A spec checker (`tests/test_install_location_spec.py`) fails the suite when an
  install or uninstall path is hardcoded, when a teardown function deletes
  without consulting an ownership marker, or when a claimed location has no
  uninstall-side reader.
- **A canary fails the suite when a test modifies autorun's installed copy.**
  `AUTORUN_HOME` and `AUTORUN_TEST_STATE_DIR` redirect state, but nothing
  redirected the installed plugin, the harness settings pointing at it, or the
  shared marketplace registry, so a test that shelled out to an installer, or
  resolved a path from the real home instead of its fixture, edited the user's
  working install and the suite still passed. `tests/conftest.py` now
  fingerprints those artifacts at session start and reports any create, edit,
  or delete at session finish, with a non-zero exit. Only code and
  configuration are watched; sockets, PID files, logs and databases under
  `~/.autorun` are excluded because a user's own daemon writes them while the
  suite runs, and a canary with false positives gets deleted. `e2e` and
  `release` selections install on purpose and are exempt, as is
  `AUTORUN_ALLOW_LIVE_INSTALL_WRITES=1`. `tests/test_live_install_canary.py`
  exercises every branch against a fake home, including an end-to-end pytest
  run whose test writes to the install and must exit non-zero; a canary nobody
  has seen fail reads as coverage while providing none.
- `_expand_home` gives `~` expansion a single seam; install and uninstall
  previously resolved through `Path.home()` and `Path.expanduser()`
  respectively, which differ under test.
- **`uv.lock` is committed.** CI runs `uv sync --locked`, which needs the
  lockfile in the checkout; without it the flag pinned nothing, because the
  matrix jobs happened to run `uv run` first and that writes a lockfile as a
  side effect. Contributors get the same resolution CI does. The lockfile is
  not published in the wheel or sdist, so it does not constrain consumers.
- **The CI matrix covers Python 3.10 through 3.14**, plus dedicated coverage,
  release-artifact, tmux, and state-benchmark jobs. The added versions found
  two real breaks: an unguarded `tomllib` import, which is stdlib only on
  3.11+, and multiprocessing tests that relied on workers inheriting the
  parent's environment, which stops holding when 3.14 makes forkserver the
  default start method on Linux.

## [0.12.0]

Baseline for this changelog. See `git log` for history before it.
