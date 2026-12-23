---
description: Read autorun.config.json and your rule files again
---

# Reload settings and rules

Reads `~/.autorun/autorun.config.json` and your rule files
(`.claude/autorun.*.local.md`) again, then reports how many guard rules are
loaded. The model cannot run it.

**Usage**: `/ar:reload`

1. A setting you removed from the file returns to its default.
2. If the file is not valid JSON, the settings already loaded stay in use and
   the reply says what is wrong.
3. A misspelled setting name, or a value of the wrong type, is ignored without
   a message, and that setting uses its default.
4. Timeouts and the daemon's memory and log limits are read when the daemon
   starts. Use `/ar:restart-daemon` for those.
