---
description: Stop the git commit reminder, turn it back on, or set how often it shows
argument-hint: "[--global] [off|on|<git commands between reminders>]"
---

# Git Commit Reminder

The reminder is the advice that starts "Git commit reminder: 1) Concrete terms".
It never blocks a command. By default it shows on a session's first git
command, on every 50th git command after that, and again after a compaction.

- `/ar:git-commit-reminder off` — stop it in this session
- `/ar:git-commit-reminder on` — turn it back on at the configured rate
- `/ar:git-commit-reminder 200` — show it every 200 git commands; `1` shows it on each one
- `/ar:git-commit-reminder --global off` — stop it in every session, this one included
- `/ar:git-commit-reminder` — show the current setting

A session's own setting wins over a `--global` one. A change applies from the
next git command and does not change which git commands are blocked. Only the
user can run this command.
