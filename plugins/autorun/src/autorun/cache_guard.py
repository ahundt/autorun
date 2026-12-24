"""/ar:cache — cache-pressure / cache-miss protection gate.

Single-file feature. Exports:
    parse_quantity, PERMANENT           — token/percent parser
    is_cache_enabled, set_cache_enabled — toggle query/update
    CacheGuardConfig, CacheGuard        — decision logic
    grant_override, purge_stale_overrides — ScopedAllow lifecycle
    cache_command                       — /ar:cache subcommand dispatcher
    _read_jsonl_tail                    — JSONL bounded-tail reader

Four tests, all read from the transcript: `expired` at prompt time
(CacheGuard.check_prompt_after_expiry; holds by default on human entrypoints), and
`ratio`, `read`, `age` at tool time (CacheGuard.check; off until
`/ar:cache on`). No new sync primitive, no new state file.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Optional

from .config import CONFIG, detect_cli_type, read_user_config
from .platforms import format_commands_for_cli, platform_for
from .scoped_allow import (
    ScopedAllow, _PERMANENT_KEYWORDS,
    call_fingerprint, fingerprint_call, parse_scope_args, parse_duration,
)
from .logging_utils import get_logger
from .session_manager import session_state

logger = get_logger(__name__)

if TYPE_CHECKING:
    from .core import EventContext


# ── sentinels ─────────────────────────────────────────────────────────

PERMANENT = None          # Returned by parse_quantity("perm") — means "axis disabled"
_PERMANENT_WORDS = _PERMANENT_KEYWORDS


# ── parse_quantity ────────────────────────────────────────────────────

_TOKEN_RE = re.compile(
    r"^\s*(?P<neg>-)?(?P<num>\d+(?:\.\d+)?|\.\d+)\s*(?P<suf>[kKmM]?)\s*$"
)
_PERCENT_RE = re.compile(
    r"^\s*(?P<num>\d+(?:\.\d+)?|\.\d+)\s*%\s*$"
)


def parse_quantity(s: str, *, expect: Literal["tokens", "percent"]):
    """Parse a quantity string.

    ``expect="tokens"`` — returns ``int`` or ``PERMANENT`` (``None``). Accepts:
      - bare integers with commas/underscores: ``50000``, ``50,000``, ``50_000``
      - ``k`` / ``K`` suffix (×1 000):        ``50k``, ``200K``
      - ``m`` / ``M`` suffix (×1 000 000):    ``.5M``, ``1.5M``, ``2m``
      - permanent sentinel words:             ``perm`` / ``permanent`` / ``p``
        (canonical set from scoped_allow — same grammar as /ar:ok).

    ``expect="percent"`` — returns ``float`` in ``[0, 1]``. Accepts:
      - percent syntax:       ``85%``, ``92%``, ``100%``
      - bare decimal ≤ 1:     ``0.85``, ``0.5``

    Raises ``ValueError`` on malformed input.
    """
    if not isinstance(s, str):
        raise ValueError(f"parse_quantity requires str, got {type(s).__name__}")
    raw = s.strip()
    if not raw:
        raise ValueError("parse_quantity: empty input")

    if expect == "tokens":
        if raw.lower() in _PERMANENT_WORDS:
            return PERMANENT
        cleaned = raw.replace(",", "").replace("_", "")
        m = _TOKEN_RE.match(cleaned)
        if not m or m.group("neg"):
            raise ValueError(f"parse_quantity: cannot parse tokens {s!r}")
        n = float(m.group("num"))
        suf = m.group("suf").lower()
        if suf == "k":
            n *= 1_000
        elif suf == "m":
            n *= 1_000_000
        return int(n)

    if expect == "percent":
        m = _PERCENT_RE.match(raw)
        if m:
            v = float(m.group("num")) / 100.0
        else:
            try:
                v = float(raw)
            except ValueError as e:
                raise ValueError(f"parse_quantity: cannot parse percent {s!r}") from e
        if not (0.0 <= v <= 1.0):
            raise ValueError(f"parse_quantity: percent {s!r} out of [0, 1]")
        return v

    raise ValueError(f"parse_quantity: unknown family {expect!r}")


# ── toggle ───────────────────────────────────────────────────────────

_GLOBAL_SESSION_ID = "__global__"
_GLOBAL_WORDS = ("global", "--global")  # `--global` as in /ar:ok --global


def cache_scope_session(args: str, session_id: str) -> str:
    """The session whose state `/ar:cache <args>` writes: the global one when `args` starts with a global word."""
    first = (args or "").split(None, 1)[:1]
    return _GLOBAL_SESSION_ID if first and first[0].lower() in _GLOBAL_WORDS else session_id


# flat dict: {enabled, expired_prompt_action, expires_at, prior}. `prior` is
# the whole entry a timed toggle replaced, or None when there was none;
# entries written by older builds hold a bool there.
_TOGGLE_KEY = "cache/toggle"
_EXPIRED_PROMPT_ACTIONS = ("block", "warn")


def _effective_entry(toggle) -> "dict | None":
    """The entry in force now: a timed entry past its expiry yields its prior.

    None means nothing is stored, so the caller falls back to the global
    entry and then to CONFIG. Never raises on an old or malformed shape.
    """
    if not isinstance(toggle, dict) or not toggle:
        return None
    exp = toggle.get("expires_at")
    if isinstance(exp, (int, float)) and time.time() >= exp:
        prior = toggle.get("prior")
        if isinstance(prior, bool):
            return {"enabled": prior}
        return _effective_entry(prior)
    return toggle


_BUILT_IN_PROMPT_ACTION = "block"  # config.py's default for cache_guard_expired_prompt_action
_unknown_actions_logged: set = set()


def _configured_prompt_action() -> "str | None":
    """The config file's prompt action: `block`, `warn`, or None for `off`.

    `off` (any case) or null turns the check off, the word `/ar:cache off`
    uses. Any other value keeps the built-in default instead of a behavior the
    user did not write, and is logged once.
    """
    raw = CONFIG.get("cache_guard_expired_prompt_action", _BUILT_IN_PROMPT_ACTION)
    if raw is None or raw is False:
        return None
    word = str(raw).strip().lower()
    if word == "off":
        return None
    if word in _EXPIRED_PROMPT_ACTIONS:
        return word
    if word not in _unknown_actions_logged:
        _unknown_actions_logged.add(word)
        logger.warning("cache_guard_expired_prompt_action %r is not block, warn or off; using %s",
                       raw, _BUILT_IN_PROMPT_ACTION)
    return _BUILT_IN_PROMPT_ACTION


def _expired_prompt_action(entry: "dict | None") -> "str | None":
    """`block`, `warn`, or None (off) for the prompt-time expiry check."""
    default = _configured_prompt_action()
    if entry is None:
        return default
    if not entry.get("enabled", False):
        return None
    action = entry.get("expired_prompt_action")
    return action if action in _EXPIRED_PROMPT_ACTIONS else default


def _hold_opted_in(entry: "dict | None") -> bool:
    """Whether the user asked for the hold, as opposed to getting the default.

    A stored "block" (`/ar:cache on`) or "block" in the user's config file.
    A toggle that records only `enabled`, from a release before the prompt
    action was stored, is not the request: it falls to the default, which
    holds on the human entrypoints and warns elsewhere.
    """
    if entry is not None and entry.get("expired_prompt_action") == "block":
        return True
    try:
        return read_user_config().get("cache_guard_expired_prompt_action") == "block"
    except Exception:
        return False


def _read_toggle(session_id: str) -> dict:
    # ONE lock total — nested global read is reentrant (session_manager.py:172-175).
    with session_state(session_id) as st:
        t = st.get(_TOGGLE_KEY)
        if _effective_entry(t) is not None:
            return t
        if session_id != _GLOBAL_SESSION_ID:
            with session_state(_GLOBAL_SESSION_ID) as gst:   # reentrant: 1 lock total
                g = gst.get(_TOGGLE_KEY)
            return g if g and isinstance(g, dict) else {}
    return {}


def is_cache_enabled(session_id: str) -> bool:
    t = _read_toggle(session_id)
    return _toggle_enabled(t)


def _toggle_enabled(toggle: dict) -> bool:
    """Resolve an enabled flag, including temporary override expiry."""
    return bool((_effective_entry(toggle) or {}).get("enabled", False))


def _read_toggle_from_ctx(ctx: object, session_id: str) -> dict:
    """Read session then global toggle through the daemon's state cache."""
    state_get = getattr(ctx, "state_get")
    toggle = state_get(_TOGGLE_KEY, None, session_id=session_id)
    if _effective_entry(toggle) is not None:
        return toggle
    if session_id != _GLOBAL_SESSION_ID:
        global_toggle = state_get(_TOGGLE_KEY, None, session_id=_GLOBAL_SESSION_ID)
        if global_toggle and isinstance(global_toggle, dict):
            return global_toggle
    return {}


def set_cache_enabled(
    session_id: str,
    enabled: bool,
    duration: float | None = None,
    expired_prompt_action: str = "block",
) -> None:
    with session_state(session_id) as st:
        current = st.get(_TOGGLE_KEY)
        exp = current.get("expires_at") if isinstance(current, dict) else None
        if isinstance(exp, (int, float)) and time.time() < exp:
            # Replacing a still-running temporary entry: its prior is the
            # standing state. Reading the effective state instead stored the
            # temporary value, so `off 1h` twice left the gate off for good.
            prior = current.get("prior")
        else:
            # The whole entry, so expiry restores the prompt action too; None
            # when this session stored nothing, so expiry falls back to the
            # global entry and then to CONFIG.
            prior = _effective_entry(current)
        entry: dict = {"enabled": enabled}
        if enabled:
            entry["expired_prompt_action"] = expired_prompt_action
        if duration is not None:
            entry["expires_at"] = time.time() + duration
            entry["prior"] = prior
        st[_TOGGLE_KEY] = entry


# ── CacheGuardConfig + UsageReading ──────────────────────────────────

_THRESHOLD_KEY = "cache/threshold"


@dataclass
class CacheGuardConfig:
    """Decision thresholds. None = axis disabled (fail-open)."""
    cache_hit_ratio_min:   float | None = None
    cache_read_tokens_min: int   | None = None
    cache_age_max_seconds: float | None = None
    # Smallest context the prompt-time expiry check applies to; None reads
    # CONFIG cache_guard_expired_min_tokens. Not an axis: see _expired_trip.
    expired_min_tokens:    int   | None = None
    # How long before expiry the desktop notification comes (cache_expiry_reminder.py);
    # 0 = none, None reads CONFIG cache_guard_notify_before_expiry_seconds.
    notify_before_seconds: float | None = None

    @classmethod
    def load(cls, session_id: str) -> "CacheGuardConfig":
        """Merge global base → session overlay in ONE lock acquisition (reentrant nested open)."""
        _fields = cls.__dataclass_fields__
        with session_state(session_id) as st:
            s_blob = st.get(_THRESHOLD_KEY)
            if session_id == _GLOBAL_SESSION_ID:
                g_blob, s_blob = s_blob, None
            else:
                with session_state(_GLOBAL_SESSION_ID) as gst:   # reentrant: 1 lock total
                    g_blob = gst.get(_THRESHOLD_KEY)
        merged: dict = {}
        for blob in (g_blob, s_blob):
            if isinstance(blob, dict):
                merged.update({k: v for k, v in blob.items() if k in _fields and v is not None})
        return cls(**merged)

    @classmethod
    def load_from_ctx(cls, ctx: object, session_id: str) -> "CacheGuardConfig":
        """Merge global and session thresholds through cached context state."""
        state_get = getattr(ctx, "state_get")
        global_blob = state_get(_THRESHOLD_KEY, None, session_id=_GLOBAL_SESSION_ID)
        session_blob = (
            None
            if session_id == _GLOBAL_SESSION_ID
            else state_get(_THRESHOLD_KEY, None, session_id=session_id)
        )
        fields = cls.__dataclass_fields__
        merged: dict = {}
        for blob in (global_blob, session_blob):
            if isinstance(blob, dict):
                merged.update({k: v for k, v in blob.items() if k in fields and v is not None})
        return cls(**merged)

    def save(self, session_id: str) -> None:
        data = {k: v for k, v in dataclasses.asdict(self).items() if v is not None}
        with session_state(session_id) as st:
            st[_THRESHOLD_KEY] = data

    @staticmethod
    def set_one(session_id: str, name: str, value: "float | None") -> None:
        """Store one threshold for one scope and leave its others as they are.

        Saving a loaded config here copied every global threshold into the
        session, which then ignored later global changes.
        """
        with session_state(session_id) as st:
            stored = st.get(_THRESHOLD_KEY)
            kept = {k: v for k, v in stored.items() if k != name} if isinstance(stored, dict) else {}
            st[_THRESHOLD_KEY] = kept if value is None else {**kept, name: value}


@dataclass
class UsageReading:
    cli: str = "claude"
    total_input_tokens:     int   | None = None
    cache_read_tokens:      int   | None = None
    cache_creation_tokens:  int   | None = None
    cache_hit_ratio:        float | None = None
    cache_age_seconds:      float | None = None
    # How long the cache this response wrote lives: 3600 for a 1-hour write,
    # 300 for a 5-minute one, None when the record does not say (Pi, Prime).
    cache_lifetime_seconds: float | None = None
    # A guess for records that state no lifetime, from the backend that
    # answered (Pi/Prime `message.api`, OpenCode `providerID`). It warns, and holds only past
    # CONFIG cache_guard_assumed_hold_factor times it.
    assumed_lifetime_seconds: float | None = None
    observed_at:            float = 0.0
    # When the response this reading came from was written (epoch seconds):
    # one value per expiry episode, since the next response changes it.
    responded_at:           float | None = None


# ── JSONL bounded-tail reader ────────────────────────────────────────

# Tail-scan window sizes (from CONFIG — see config.py "Cache Guard" section).
# A retry at 4× initial handles sessions with large tool_result payloads
# without paying O(file_size) on every PreToolUse.
_TAIL_RETRY_BYTES        = CONFIG["cache_guard_jsonl_retry_bytes"]

# Antigravity's transcript.jsonl (hook field transcriptPath) writes one
# PLANNER_RESPONSE row per model call, with its usage as top-level fields.
_ASSISTANT_TYPES = frozenset({"assistant", "model", "planner_response"})
_TIMESTAMP_KEYS  = ("timestamp", "time", "created_at", "createdAt", "ts")


def _read_jsonl_tail(path: str, *, max_bytes: int, cli: str) -> "UsageReading | None":
    """Reverse-read up to ``max_bytes`` of the JSONL and find the latest
    assistant/model entry with a usage object, or Codex `token_count` event.

    Complexity: O(max_bytes). A single retry with ``_TAIL_RETRY_BYTES`` handles
    sessions with large tool_result payloads. No unbounded file reads.
    """
    scan = _scan_json_tail if path.endswith(".json") else _scan_once
    usage = scan(path, start_from_end=max_bytes, cli=cli)
    if usage is not None:
        return usage
    if max_bytes < _TAIL_RETRY_BYTES:
        return scan(path, start_from_end=_TAIL_RETRY_BYTES, cli=cli)
    return None


def _gemini_message_reading(msg: object, *, cli: str) -> "UsageReading | None":
    """Reading from a Gemini CLI chat message: type "gemini" with
    tokens {input, cached, ...}, `input` counting the cached tokens."""
    if not isinstance(msg, dict) or msg.get("type") != "gemini":
        return None
    tokens = msg.get("tokens")
    if not isinstance(tokens, dict) or not tokens:
        return None
    return _usage_from_assistant(msg, tokens, cli=cli)


_GEMINI_JSON_TOKENS = re.compile(r'"tokens":\s*\{([^{}]*)\}')
_GEMINI_JSON_HEAD = re.compile(r'"timestamp":\s*"([^"]+)",\s*"type":\s*"(\w+)"')


def _scan_json_tail(path: str, *, start_from_end: int, cli: str) -> "UsageReading | None":
    """Gemini CLI before 0.50 wrote one pretty-printed .json per session.
    Reads only the last ``start_from_end`` bytes: the last tokens object and
    the message header (timestamp, type) nearest before it."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - start_from_end))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    found = list(_GEMINI_JSON_TOKENS.finditer(text))
    if not found:
        return None
    last = found[-1]
    heads = list(_GEMINI_JSON_HEAD.finditer(text, 0, last.start()))
    if not heads or heads[-1].group(2) != "gemini":
        return None
    try:
        tokens = json.loads("{" + last.group(1) + "}")
    except ValueError:
        return None
    return _gemini_message_reading({"type": "gemini", "timestamp": heads[-1].group(1), "tokens": tokens}, cli=cli)


def _scan_once(path: str, *, start_from_end: int, cli: str) -> "UsageReading | None":
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size == 0:
        return None
    start = max(0, size - start_from_end)
    try:
        with open(path, "rb") as f:
            f.seek(start)
            blob = f.read()
    except OSError:
        return None
    text = blob.decode("utf-8", errors="replace")
    if start > 0:
        nl = text.find("\n")
        if nl == -1:
            return None
        text = text[nl + 1:]
    lines = text.split("\n")
    for ln in reversed(lines):
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("subtype") == "compact_boundary" or obj.get("isCompactSummary") is True:
            # Claude Code's `/compact` writes these and no response with usage.
            # Every response before them measured the context it replaced, so
            # there is no reading until the next response.
            return None
        if obj.get("type") == "compacted":
            return None  # Codex's compaction marker, the same rule as compact_boundary
        payload = obj.get("payload")
        if obj.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == "token_count":
            reading = _usage_from_codex_token_count(obj, payload.get("info"), cli=cli)
            if reading is not None:
                return reading
            continue
        # Gemini CLI 0.51 chat files: a "gemini" message line, or a
        # {"$set": {"messages": [...]}} rewrite holding such messages.
        if "$set" in obj:
            rewritten = obj["$set"].get("messages") if isinstance(obj["$set"], dict) else None
            for msg in reversed(rewritten if isinstance(rewritten, list) else []):
                reading = _gemini_message_reading(msg, cli=cli)
                if reading is not None:
                    return reading
            continue
        reading = _gemini_message_reading(obj, cli=cli)
        if reading is not None:
            return reading
        entry_type = (obj.get("type") or obj.get("role") or "").lower()
        if entry_type == "message" and isinstance(obj.get("message"), dict):
            entry_type = str(obj["message"].get("role") or "").lower()
        if entry_type not in _ASSISTANT_TYPES:
            continue
        usage = _extract_usage_dict(obj)
        if usage is None:
            continue
        return _usage_from_assistant(obj, usage, cli=cli)
    return None


def _extract_usage_dict(entry: dict) -> "dict | None":
    """Locate the per-message usage dict across known CLI schemas.

    Known shapes tried, in order:
      - Anthropic / Claude Code: entry['message']['usage']
      - Top-level usage:          entry['usage']
      - Gemini (LLMResponse):     entry['usageMetadata']  or  entry['response']['usageMetadata']
      - Nested variations:        entry['message']['usageMetadata'], entry['model']['usage']

    Returns the first non-empty dict found, or None.
    """
    candidates = []
    msg = entry.get("message")
    if isinstance(msg, dict):
        candidates.append(msg.get("usage"))
        candidates.append(msg.get("usageMetadata"))
    candidates.append(entry.get("usage"))
    candidates.append(entry.get("usageMetadata"))
    resp = entry.get("response")
    if isinstance(resp, dict):
        candidates.append(resp.get("usageMetadata"))
        candidates.append(resp.get("usage"))
    model = entry.get("model")
    if isinstance(model, dict):
        candidates.append(model.get("usage"))
    if "input_tokens" in entry:
        candidates.append(entry)  # Antigravity: input_tokens, cache_read_tokens on the row itself
    for cand in candidates:
        if isinstance(cand, dict) and cand:
            return cand
    return None


def _usage_from_assistant(entry: dict, usage: dict, *, cli: str) -> UsageReading:
    """Normalise a per-message usage dict across known CLI shapes."""
    def _first_int(*keys: str) -> int:
        for k in keys:
            v = usage.get(k)
            if v is not None:
                try:
                    return int(v)
                except (TypeError, ValueError):
                    continue
        return 0

    input_tokens   = _first_int("input_tokens", "promptTokenCount", "prompt_tokens", "input")
    cache_read     = _first_int("cache_read_input_tokens", "cachedContentTokenCount",
                                "cached_content_token_count", "cache_read", "cacheRead", "cached",
                                "cache_read_tokens")
    cache_creation = _first_int("cache_creation_input_tokens", "cache_creation",
                                "cache_creation_tokens", "cacheWrite")

    # Gemini and Qwen count cached tokens inside the prompt total
    # (promptTokenCount, tokens.input); Anthropic's input_tokens excludes them.
    counts_cached = "promptTokenCount" in usage or "prompt_tokens" in usage or "cached" in usage
    denom = (input_tokens if counts_cached else input_tokens + cache_read) + cache_creation
    ratio: float | None = (cache_read / denom) if denom > 0 else None

    # Claude Code records which lifetime the response wrote. The longer one
    # decides: its part of the cache is the last to expire.
    lifetime: float | None = None
    written = usage.get("cache_creation")
    if isinstance(written, dict):
        for key, seconds in (("ephemeral_1h_input_tokens", 3600.0), ("ephemeral_5m_input_tokens", 300.0)):
            try:
                if int(written.get(key) or 0) > 0:
                    lifetime = seconds
                    break
            except (TypeError, ValueError):
                continue

    assumed: float | None = None
    msg = entry.get("message")
    api = str(msg.get("api") or msg.get("provider") or "") if isinstance(msg, dict) else ""
    if lifetime is None and "openai" in api.lower():
        assumed = CONFIG["cache_guard_openai_assumed_lifetime_seconds"] or None
    elif lifetime is None and cli == "gemini":
        assumed = CONFIG["cache_guard_gemini_assumed_lifetime_seconds"] or None

    # Clock-skew handling: far-future timestamps (beyond tolerance) → age = None
    # (fail-open), not clamped 0 which would silently suppress age-axis trips.
    age: float | None = None
    responded_at: float | None = None
    _clock_skew_tol = CONFIG["cache_guard_clock_skew_tolerance_s"]
    for k in _TIMESTAMP_KEYS:
        raw = entry.get(k)
        if raw is None:
            continue
        t = _parse_ts(raw)
        if t is None:
            continue
        responded_at = t
        delta = time.time() - t
        if delta >= 0:
            age = delta
        elif -delta <= _clock_skew_tol:
            age = 0.0   # small negative drift → treat as "just happened"
        else:
            age = None  # far-future timestamp → unknown → fail-open
        break

    return UsageReading(
        cli=cli,
        total_input_tokens=denom if denom > 0 else None,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        cache_hit_ratio=ratio,
        cache_age_seconds=age,
        cache_lifetime_seconds=lifetime,
        assumed_lifetime_seconds=assumed,
        observed_at=time.time(),
        responded_at=responded_at,
    )


def _usage_from_codex_token_count(entry: dict, info, *, cli: str) -> "UsageReading | None":
    """A Codex rollout `token_count` event's `info.last_token_usage`, or None.

    OpenAI's `input_tokens` already contains the cached and cache-write
    tokens (codex-rs codex-api/src/sse/responses.rs `From<ResponseCompletedUsage>`
    and its test: 100 input = 40 cached + 60 written; protocol.rs
    `non_cached_input` = input - cached), so it is the whole context. The
    first event of a turn has `info: null`, and the one written right after
    a compaction reports 0 input; neither is a reading.
    """
    last = info.get("last_token_usage") if isinstance(info, dict) else None
    if not isinstance(last, dict):
        return None
    try:
        total = int(last.get("input_tokens") or 0)
        cached = int(last.get("cached_input_tokens") or 0)
        written = int(last.get("cache_write_input_tokens") or 0)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    reading = _usage_from_assistant(entry, {
        "input_tokens": max(0, total - cached - written),
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": written,
    }, cli=cli)
    # Codex is OpenAI-backed and records no cache lifetime.
    return dataclasses.replace(
        reading, assumed_lifetime_seconds=CONFIG["cache_guard_openai_assumed_lifetime_seconds"] or None)


def _usage_from_opencode_message(record: dict, *, cli: str) -> "UsageReading | None":
    """Read OpenCode's assistant-message fields (``EventContext.last_response_usage``).

    OpenCode stores ``tokens.input`` as the input that missed the cache
    (input minus cache read minus cache write), so the prompt's size is
    input + cache.read + cache.write, as for Claude. ``time.completed`` is in
    epoch milliseconds. No lifetime is recorded; an OpenAI provider gets the
    OpenAI guess and every other one the generic default.
    """
    tokens, times = record.get("tokens"), record.get("time")
    if not isinstance(tokens, dict) or not isinstance(times, dict):
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    completed = times.get("completed")
    usable = isinstance(completed, (int, float)) and not isinstance(completed, bool) and completed > 0
    entry = {
        "timestamp": completed / 1000.0 if usable else None,
        "message": {"provider": str(record.get("providerID") or "")},
    }
    usage = {"input": tokens.get("input"), "cache_read": cache.get("read"), "cacheWrite": cache.get("write")}
    return _usage_from_assistant(entry, usage, cli=cli)


def _parse_ts(raw) -> "float | None":
    """Accept epoch seconds (int/float) OR ISO-8601 strings. None on failure."""
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    if isinstance(raw, str) and raw:
        return _parse_iso(raw)
    return None


def _parse_iso(ts: str) -> float | None:
    try:
        from datetime import datetime, timezone
        s = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


# ── declarative axis table ────────────────────────────────────────────

@dataclass(frozen=True)
class _Axis:
    field: str        # CacheGuardConfig attribute (threshold side)
    usage_field: str  # UsageReading attribute (measurement side)
    cmp: str          # "lt" → trip when usage < threshold; "gt" → trip when usage > threshold
    trip_fmt: str     # format: {u}=usage value, {t}=threshold value
    status_fmt: str   # format for _render_status: {t}=threshold value
    gemini_ok: bool   # False → axis data unavailable on Gemini → always fail-open
    set_key: str      # user-facing name for /ar:cache set <key>; "" = not user-settable
    parser: str       # "percent", "tokens", or "duration" — drives _cmd_set parsing

_AXES: tuple[_Axis, ...] = (
    _Axis("cache_hit_ratio_min",   "cache_hit_ratio",     "lt",
          "ratio {u:.2f} < {t:.2f}",
          "ratio floor:         {t:.2f}", gemini_ok=False, set_key="ratio",  parser="percent"),
    _Axis("cache_read_tokens_min", "cache_read_tokens",   "lt",
          "cache_read {u:,} < {t:,}",
          "cache_read floor:    {t:,}",  gemini_ok=False, set_key="read",   parser="tokens"),
    _Axis("cache_age_max_seconds", "cache_age_seconds",   "gt",
          "age {u:.0f}s > {t:.0f}s",
          "age ceiling:         {t:.0f}s", gemini_ok=True,  set_key="age",    parser="duration"),
)

# Only axes that are user-settable (set_key != "")
_AXES_SET_MAP: dict[str, _Axis] = {ax.set_key: ax for ax in _AXES if ax.set_key}
# The prompt-time expiry check's context floor; a `set` key that is not an axis.
_EXPIRED_MIN_TOKENS_KEY = "expired-min-tokens"
# The desktop notification before expiry; also not an axis.
_NOTIFY_BEFORE_KEY = "notify-before"


def _expired_min_tokens(cfg: CacheGuardConfig) -> int:
    floor = cfg.expired_min_tokens
    return CONFIG["cache_guard_expired_min_tokens"] if floor is None else floor


def _notify_before_seconds(cfg: CacheGuardConfig) -> float:
    lead = cfg.notify_before_seconds
    return CONFIG["cache_guard_notify_before_expiry_seconds"] if lead is None else lead


def _expired_trip(usage: Optional[UsageReading], cfg: CacheGuardConfig) -> bool:
    """True when the last response's cache has expired on a large context.

    Two measurements against each other, which an `_AXES` row (one field
    against one threshold) cannot express.
    """
    left = seconds_until_expiry(usage, cfg)
    return left is not None and left < 0


def seconds_until_expiry(usage: Optional[UsageReading], cfg: CacheGuardConfig) -> "float | None":
    """Seconds until the last response's cache expires, negative once it has.

    None when there is no large cache to lose: missing data, a context below
    the floor, or no cached tokens. The lifetime is the one the record wrote,
    else the user's `age`, else CONFIG's documented default
    (`_expiry_lifetime`).
    """
    if usage is None or usage.cache_age_seconds is None or usage.total_input_tokens is None:
        return None
    lifetime, source = _expiry_lifetime(usage, cfg)
    if lifetime is None or usage.total_input_tokens < _expired_min_tokens(cfg):
        return None
    # A recorded lifetime comes from the row's own cache-write counts, so it
    # is evidence of a cache even when the aggregate fields are absent.
    if source != "record" and (usage.cache_read_tokens or 0) + (usage.cache_creation_tokens or 0) <= 0:
        return None
    return lifetime - usage.cache_age_seconds


def _expiry_lifetime(usage: UsageReading, cfg: CacheGuardConfig) -> "tuple[float | None, str]":
    """(seconds, source) of the cache lifetime: "record" (the response wrote it),
    "age" (the user's `/ar:cache set age`), or "default" (a guess; None when off)."""
    if usage.cache_lifetime_seconds:
        return usage.cache_lifetime_seconds, "record"
    if cfg.cache_age_max_seconds:
        return cfg.cache_age_max_seconds, "age"
    if usage.assumed_lifetime_seconds:
        return usage.assumed_lifetime_seconds, "default"
    return CONFIG["cache_guard_default_lifetime_seconds"] or None, "default"


def _assumed_lifetime_long_past(usage: UsageReading) -> bool:
    """True when a backend-specific guess is so far exceeded that a hold is safe.

    Only `assumed_lifetime_seconds` (a measured backend, not CONFIG's generic
    default) qualifies, and only past CONFIG cache_guard_assumed_hold_factor
    times it.
    """
    factor = CONFIG["cache_guard_assumed_hold_factor"]
    assumed = usage.assumed_lifetime_seconds
    return bool(factor and assumed and (usage.cache_age_seconds or 0) >= factor * assumed)


def _which_axes_trip(cfg: CacheGuardConfig, usage: Optional[UsageReading]) -> list[str]:
    """Return trip messages for every axis that fires."""
    if usage is None:
        return []
    trips = []
    for ax in _AXES:
        t = getattr(cfg, ax.field, None)
        u = getattr(usage, ax.usage_field, None)
        if t is None or u is None:
            continue
        if (u < t) if ax.cmp == "lt" else (u > t):
            trips.append(ax.trip_fmt.format(u=u, t=t))
    return trips


# ── CacheGuard ────────────────────────────────────────────────────────

_DEFAULT_JSONL_MAX_BYTES = CONFIG["cache_guard_jsonl_scan_bytes"]
_MEMO_TTL_SECONDS        = CONFIG["cache_guard_memo_ttl_seconds"]
_GRANT_KEY = "cache/overrides"
_LAST_USAGE_KEY = "cache/last_usage"
# "sha256-of-prompt@response-time" of prompts the expiry check blocked; the
# same text then passes within that expiry only.
_RESENT_PROMPTS_KEY = "cache/blocked_prompts"
_RESENT_PROMPTS_KEPT = 50  # ponytail: oldest dropped; a block is rare, 50 covers a session
# The text of the prompt held last, so `/ar:cache ok` can send it in its place.
_HELD_PROMPT_KEY = "cache/held_prompt"
# Claude Code keeps hook context up to 10,000 characters; a longer held prompt
# is not forwarded, and the user resends it instead.
_FORWARD_MAX_CHARS = 9_000
# Said by the hold message and by the `off` reply: `off` stops autorun's check only.
_CACHING_UNAFFECTED = "prompt caching stays on"


def _held_digests(stored) -> list:
    """The stored holds, or [] when nothing usable is stored."""
    return stored if isinstance(stored, list) else []


@dataclass
class CacheGuard:
    session_id: str
    config: CacheGuardConfig = field(default_factory=CacheGuardConfig)

    @classmethod
    def from_session(cls, session_id: str | None = None) -> "CacheGuard":
        sid = (session_id or os.environ.get("CLAUDE_SESSION_ID")
               or os.environ.get("GEMINI_SESSION_ID") or "unknown")
        return cls(session_id=sid, config=CacheGuardConfig.load(sid))

    @classmethod
    def from_ctx(cls, ctx: object) -> "CacheGuard":
        sid = getattr(ctx, "session_id", None) or "unknown"
        return cls(session_id=sid, config=CacheGuardConfig.load_from_ctx(ctx, sid))

    # ── main entry point ─────────────────────────────────────────

    def check(self, ctx: object) -> Optional[dict]:
        """Returns None (allow) or ctx.deny(msg) (block)."""
        if hasattr(ctx, "state_get"):
            enabled = _toggle_enabled(_read_toggle_from_ctx(ctx, self.session_id))
        else:
            enabled = is_cache_enabled(self.session_id)
        if not enabled:
            return None
        usage = self._read_usage(ctx)
        trips = _which_axes_trip(self.config, usage)
        if not trips:
            return None
        if self._consume_override(ctx):
            return None
        return ctx.deny(self._render_block(usage, trips))  # type: ignore[union-attr]

    def _expiry_verdict(self, ctx: EventContext, event: str) -> "tuple[UsageReading | None, str | None, bool]":
        """(reading, "hold" | "notice" | None, offer_hold) for an expired cache at ``event``.

        "hold" where the platform can block ``event``, the lifetime was
        recorded, and the session opted in or the entrypoint is a known human
        one; "notice" where the check runs but cannot or may not hold.
        """
        entry = _effective_entry(_read_toggle_from_ctx(ctx, self.session_id))
        action = _expired_prompt_action(entry)
        if action is None:
            return None, None, False
        # A response may have arrived since the last tool or prompt check.
        usage = self._read_usage(ctx, fresh=True)
        if not _expired_trip(usage, self.config):
            return usage, None, False
        platform = platform_for(ctx.cli_type)
        can_hold = (
            event in platform.hook_protocol.context_events_with_block_decision
            and (_expiry_lifetime(usage, self.config)[1] != "default" or _assumed_lifetime_long_past(usage))
        )
        # Unmarked SDK sends can look like typed prompts. Only known human
        # entrypoints hold without the user's explicit opt-in.
        default_warn = (
            not _hold_opted_in(entry)
            and ctx.harness_entrypoint not in platform.human_prompt_entrypoints
        )
        if action == "warn" or not can_hold or default_warn:
            return usage, "notice", can_hold and default_warn
        return usage, "hold", False

    def upcoming_expiry(self, ctx: EventContext) -> "tuple[UsageReading, float, float] | None":
        """(reading, seconds left, notice lead) while a large cache is still alive.

        None when there is nothing to warn about: the checks or the notice are
        off, no large cache, a lifetime no longer than the lead, or expired.
        """
        lead = _notify_before_seconds(self.config)
        entry = _effective_entry(_read_toggle_from_ctx(ctx, self.session_id))
        if not lead or _expired_prompt_action(entry) is None:
            return None
        usage = self._read_usage(ctx, fresh=True)
        left = seconds_until_expiry(usage, self.config)
        if left is None or left <= 0 or _expiry_lifetime(usage, self.config)[0] <= lead:
            return None
        return usage, left, lead

    def _passes_held_text(self, ctx: EventContext, event: str, digest: str, usage: UsageReading) -> bool:
        """True when the user already chose to pay for this text in this expiry.

        A resend of held text, or an `ok` grant, passes once and is spent;
        otherwise the hold is recorded so the same text passes next time.
        """
        # A hold is valid for the expiry it happened in: the next response
        # changes `responded_at`, so a later expiry holds the same text again,
        # and two hooks for one prompt (same expiry) both see the pass.
        hold = f"{digest}@{int(usage.responded_at or 0)}"
        resent = hold in _held_digests(ctx.state_get(_RESENT_PROMPTS_KEY, []))
        # Keyed on the text: a prompt has no tool input, so the tool
        # fingerprint is the same for every prompt, and ScopedAllow's
        # parallel-hook grace would let one `ok` pass the next prompt too.
        granted = self._consume_override(ctx, fingerprint_call(self.session_id, event, digest))
        if resent or granted:
            return True
        ctx.state_update(
            _RESENT_PROMPTS_KEY, lambda kept: [*_held_digests(kept), hold][-_RESENT_PROMPTS_KEPT:], [])
        return False

    def check_prompt_after_expiry(self, ctx: EventContext) -> Optional[dict]:
        """Prompt-time check: None, or a denial when the cache has expired.

        Runs only the `expired` test (`_expired_trip`); the user's `ratio`,
        `read` and `age` thresholds stay at tool time in `check`. The caller
        decides which prompts reach it (the user's own, never a command).
        """
        usage, verdict, offer_hold = self._expiry_verdict(ctx, "UserPromptSubmit")
        if verdict is None:
            return None
        if verdict == "notice":
            message = _render_expired(usage, self.config, ctx.cli_type, blocking=False, offer_hold=offer_hold, session_id=ctx.session_id)
            return ctx.respond("allow", message, to_ai=False)
        prompt = (ctx.prompt or "").strip()
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        if digest in _held_digests(ctx.state_get(_RESENT_PROMPTS_KEY, [])):
            # 1.0.0rc4 stored the bare digest. A prompt it held passes its
            # resend, and the record is rewritten so it ends with this expiry.
            # It never removed a digest whose resend had passed, so this text
            # may have been held days ago: it passes with the cost notice.
            hold = f"{digest}@{int(usage.responded_at or 0)}"
            ctx.state_update(
                _RESENT_PROMPTS_KEY,
                lambda kept: [hold if h == digest else h for h in _held_digests(kept)], [])
            return ctx.respond(
                "allow", _render_expired(usage, self.config, ctx.cli_type, blocking=False, session_id=ctx.session_id), to_ai=False)
        if self._passes_held_text(ctx, "UserPromptSubmit", digest, usage):
            if ctx.state_get(_HELD_PROMPT_KEY):
                ctx.state_set(_HELD_PROMPT_KEY, None)  # sent now: `ok` must not send it again
            return None  # the user chose to pay, this once
        ctx.state_set(_HELD_PROMPT_KEY, {"text": prompt, "hold": f"{digest}@{int(usage.responded_at or 0)}"})
        return ctx.deny(_render_expired(usage, self.config, ctx.cli_type, session_id=ctx.session_id))

    def take_held_prompt(self, ctx: EventContext) -> Optional[str]:
        """The prompt held in the current expiry, removed so it is sent once.

        None when nothing is held, a response has arrived since the hold
        (that text was answered or the cache was written again), or the text
        is too long to carry as hook context.
        """
        stored = ctx.state_get(_HELD_PROMPT_KEY)
        if not stored:
            return None
        ctx.state_set(_HELD_PROMPT_KEY, None)
        text = stored.get("text") if isinstance(stored, dict) else None
        if not isinstance(text, str) or not text or len(text) > _FORWARD_MAX_CHARS:
            return None
        usage = self._read_usage(ctx, fresh=True)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if usage is None or stored.get("hold") != f"{digest}@{int(usage.responded_at or 0)}":
            return None
        return text

    def check_compact_after_expiry(self, ctx: EventContext) -> Optional[dict]:
        """Hold a manual `/compact` that would re-send an expired cache.

        Summarising sends the whole old context once more, so on an expired
        cache `/compact` costs what the prompt after it would have. An
        automatic compaction is never held: blocking it leaves the context
        over its limit. Where it would only warn it stays silent, because a
        PreCompact hook's output becomes compaction instructions.
        """
        if ctx.source != "manual":
            return None
        usage, verdict, _ = self._expiry_verdict(ctx, "PreCompact")
        if verdict != "hold":
            return None
        # A NUL keeps these apart from the digest of any typed prompt.
        text = "\0/compact\0" + (ctx.prompt or "").strip()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if self._passes_held_text(ctx, "PreCompact", digest, usage):
            return None
        return ctx.deny(_render_expired(usage, self.config, ctx.cli_type, compacting=True, session_id=ctx.session_id))

    _INVALIDATING_EVENTS = frozenset({
        "PreCompact",   "PostCompact",    # Claude Code: summarise lifecycle
        "SessionStart",                   # Claude Code + Gemini: session re-entry
        "PreCompress",                    # Gemini CLI: advisory pre-compression
    })

    def on_compaction_event(self, event: str, ctx: object | None = None) -> None:
        """Invalidate usage memo on compaction/session events.

        Fires on PreCompact/PostCompact/SessionStart (Claude Code) and
        PreCompress/SessionStart (Gemini). Daemon-backed hooks clear the
        advisory memo in volatile state; direct callers retain the durable
        fallback used when no process survives to hold a memo.
        """
        if (event or "") not in self._INVALIDATING_EVENTS:
            return
        if ctx is not None and hasattr(ctx, "state_set_volatile"):
            ctx.state_set_volatile(_LAST_USAGE_KEY, None)  # type: ignore[union-attr]
            return
        with session_state(self.session_id) as st:
            if _LAST_USAGE_KEY in st:
                del st[_LAST_USAGE_KEY]

    # ── usage resolution ─────────────────────────────────────────

    def _read_usage(self, ctx: object, *, fresh: bool = False) -> Optional[UsageReading]:
        """Read the memo unless fresh is required; memoise the bounded scan result.

        Daemon-backed hooks read and write the memo only in ThreadSafeDB's
        volatile cache. Direct mode falls back to durable session state because
        no process survives to reuse an in-memory value.
        """
        if hasattr(ctx, "state_get"):
            memo = ctx.state_get(_LAST_USAGE_KEY)  # type: ignore[union-attr]
        else:
            with session_state(self.session_id) as st:
                memo = st.get(_LAST_USAGE_KEY)
        if not (memo and (time.time() - memo.get("observed_at", 0)) < _MEMO_TTL_SECONDS):
            memo = None
        if memo and not fresh:
            return _usage_from_memo(memo)

        path = getattr(ctx, "transcript_path", None)
        if path:
            path = os.path.expanduser(str(path))
        cli = getattr(ctx, "cli_type", None) or detect_cli_type() or "claude"
        if path:
            usage = _read_jsonl_tail(path, max_bytes=_DEFAULT_JSONL_MAX_BYTES, cli=cli)
        else:
            # A bridge with no transcript file (OpenCode) sends the record itself.
            record = ctx.last_response_usage  # type: ignore[attr-defined]
            usage = _usage_from_opencode_message(record, cli=cli) if record else None
        if usage is None:
            # No path on the frame, or one that no longer reads: the memo,
            # while it is within its lifetime, is still the last response.
            return _usage_from_memo(memo) if memo else None
        if memo and memo.get("responded_at") == usage.responded_at:
            return usage  # same response: keep the memo's age, do not renew it
        if usage is not None:
            if hasattr(ctx, "state_set_volatile"):
                ctx.state_set_volatile(  # type: ignore[union-attr]
                    _LAST_USAGE_KEY, dataclasses.asdict(usage)
                )
            else:
                _memoise(self.session_id, usage)
        return usage

    # ── decision axes ────────────────────────────────────────────

    def _which_axes_trip(self, usage: Optional[UsageReading]) -> list[str]:
        return _which_axes_trip(self.config, usage)

    # ── overrides ────────────────────────────────────────────────

    def _consume_override(self, ctx: object, call_id: str | None = None) -> bool:
        """Spend a session override, else a `/ar:cache global ok` one."""
        call_id = call_id or call_fingerprint(ctx)
        return _consume_by_call_id(self.session_id, call_id) or _consume_by_call_id(_GLOBAL_SESSION_ID, call_id)

    # ── UX ──────────────────────────────────────────────────────

    def _render_block(self, usage: Optional[UsageReading], trips: list[str]) -> str:
        heading = "ar:cache BLOCKED — prompt cache is cold"
        axes = "\n".join(f"  • {t}" for t in trips)
        hint = (
            "\nTo proceed anyway:"
            "\n  /ar:cache ok 5m          # allow for 5 minutes"
            "\n  /ar:cache ok 3           # allow next 3 tool uses"
            "\n  /ar:cache ok perm        # allow until axes clear or session end"
            "\n\nTo change thresholds:"
            "\n  /ar:cache set ratio 0.30"
            "\n  /ar:cache set read 25k"
            "\n  /ar:cache set age 10m"
            "\n\nTo disable the gate entirely:"
            "\n  /ar:cache off             # this session"
            "\n  /ar:cache off 1h          # next hour only"
            "\n  /ar:cache global off      # all sessions"
            "\n\nTo re-arm immediately (cancel outstanding ok grants):"
            "\n  /ar:cache no"
        )
        return f"{heading}\n\nTripped axes:\n{axes}\n{hint}"


def _duration_words(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return f"{int(seconds)} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} m" if hours and minutes else f"{hours} h" if hours else f"{minutes} m"


def token_words(count: int) -> str:
    return f"{round(count / 1000):,}k" if count >= 1000 else f"{count:,}"


def _render_expired(
    usage: UsageReading,
    cfg: CacheGuardConfig,
    cli_type: str | None,
    *,
    blocking: bool = True,
    offer_hold: bool = False,
    compacting: bool = False,
    session_id: str | None = None,
) -> str:
    """The prompt-time message, with commands in the harness's spelling.

    The first line alone says what happened, what it costs, the threshold,
    how to proceed and how to save, because hosts show it right after their
    own "blocked by hook:" label and readers stop there. Names no tool-time
    axis or hint.
    """
    lifetime, source = _expiry_lifetime(usage, cfg)
    ago = _duration_words(max(0.0, (usage.cache_age_seconds or 0) - (lifetime or 0)))
    guessed = source == "default"
    assumed = f" (assuming a {_duration_words(lifetime or 0)} lifetime)" if guessed else ""
    tokens = token_words(usage.total_input_tokens or 0)
    # (label, commands, follow-up sentence). Commands sit alone on their lines.
    sections = [
        ("Cut the cost:", ["/clear"] if cli_type == "claude" else [],
         ("Or start" if cli_type == "claude" else "Start") + " a new session"
         + ("." if compacting else " or combine requests into one prompt.")),
        (f"Stop the check in this session ({_CACHING_UNAFFECTED}):", ["/ar:cache off"], ""),
        ("Turn off the global default (session settings still win):", ["/ar:cache global off"], ""),
    ]
    life = f"{_duration_words(lifetime)} " if lifetime and not guessed else ""
    floor = _expired_min_tokens(cfg)
    floor_words = token_words(floor)
    claude = cli_type == "claude"
    # Anthropic bills a cache write above the input price; OpenAI-backed
    # harnesses record no cache writes, so there it is the lost discount.
    price = "at cache-write price" if usage.cache_creation_tokens else "uncached"
    sender = "/compact pays" if compacting else "resending pays" if blocking else "this prompt paid"
    facts = (f"{tokens}-token context, {life}cache expired {ago} ago{assumed} (threshold {floor_words});"
             f" {sender} for all {tokens} {price}")
    cheaper = "/clear to save" if claude else "start a new session to save"
    if session_id:
        cheaper += f" (resume later: claude --resume {session_id})" if claude else f" (session {session_id})"
    if blocking and compacting:
        head = f"autorun cost saver held /compact: {facts}. Run /compact again to proceed, or {cheaper}."
        sections = [
            # Not `/ar:cache ok`: on Claude Code that is a model request at
            # the same price, and it would not run the compaction.
            *sections,
            ("Warn without holding:", ["/ar:cache warn"], ""),
        ]
    elif blocking:
        head = f"autorun cost saver held this prompt: {facts}. Send again to proceed, or {cheaper}."
        sections = [
            ("Also proceeds once:", ["/ar:cache ok"], ""),
            *sections,
            ("Warn without holding:", ["/ar:cache warn"], ""),
        ]
    else:
        head = f"autorun cost notice, prompt sent: {facts}. Next time, {cheaper}."
        if offer_hold:
            sections.insert(0, ("Hold prompts in this session:", ["/ar:cache on"], ""))
        if guessed:
            sections.insert(0, ("This session's record states no cache lifetime. Set the one your provider uses:",
                                ["/ar:cache set age 1h"], ""))
    larger = max(2 * floor, 200_000)
    sections.append(("Check only larger contexts:", [f"/ar:cache set expired-min-tokens {larger // 1000}k"], ""))
    body = "\n".join(
        "\n".join([label, *(f"  {command}" for command in commands), *([note] if note else [])])
        for label, commands, note in sections
    )
    return format_commands_for_cli(f"{head}\n\n{body}", cli_type)


# ── grants + override helpers ─────────────────────────────────────────

def grant_override(
    session_id: str,
    *,
    ttl_seconds: float | None = None,
    uses: int | None = None,
    permanent: bool = False,
) -> None:
    """Persist a ScopedAllow-shaped grant under cache/overrides for this session."""
    sa = ScopedAllow(
        pattern="__cache__",
        pattern_type="literal",
        granted_at=time.time(),   # always set for status_label() remaining-time display
        ttl_seconds=ttl_seconds,
        remaining_uses=None if permanent else uses,
    )
    with session_state(session_id) as st:
        existing = list(st.get(_GRANT_KEY, []))
        existing.append(sa.to_dict())
        st[_GRANT_KEY] = existing


def _consume_by_call_id(session_id: str, call_id: str) -> bool:
    """Consume one ScopedAllow grant, inlining GC of expired entries.

    Time comes from this module's clock, the one `grant_override` stamps
    grants with and the toggles expire by, so a test can drive all three.
    """
    with session_state(session_id) as st:
        now = time.time()  # after the wait for the lock, or an expired grant passes
        grants_raw = list(st.get(_GRANT_KEY, []))
        live: list[dict] = []
        consumed_any = False
        for gd in grants_raw:
            try:
                g = ScopedAllow.from_dict(gd)
            except Exception:
                continue             # malformed — drop (GC inline)
            if not g.is_valid(call_id, now=now):
                continue             # expired/exhausted — drop (GC inline)
            if not consumed_any:
                new_g = g.consume(call_id, now=now)
                consumed_any = True
                if new_g.is_valid(call_id, now=now):
                    live.append(new_g.to_dict())
            else:
                live.append(g.to_dict())
        if consumed_any or len(live) < len(grants_raw):
            st[_GRANT_KEY] = live
    return consumed_any


def purge_stale_overrides(session_id: str, *, ctx: object | None = None) -> None:
    """GC expired/exhausted grants from cache/overrides without consuming any.

    Called on SessionStart to keep the list tidy. The consume path also GCs
    inline, so this is maintenance-only — safe to skip if it fails (fail-open).
    """
    def live_grants(raw):
        live = []
        for gd in raw:
            try:
                grant = ScopedAllow.from_dict(gd)
            except Exception:
                continue
            if grant.is_valid():
                live.append(grant.to_dict())
        return live

    if ctx is not None:
        grants = ctx.state_get(_GRANT_KEY, []) or []
        if not all(_safe_is_valid(grant) for grant in grants):
            ctx.state_update(_GRANT_KEY, live_grants, [])
        return
    with session_state(session_id) as st:
        grants_raw = list(st.get(_GRANT_KEY, []))
        live = live_grants(grants_raw)
        if len(live) < len(grants_raw):
            st[_GRANT_KEY] = live


def _clear_overrides(session_id: str) -> None:
    with session_state(session_id) as st:
        if _GRANT_KEY in st:
            del st[_GRANT_KEY]


# ── usage helpers ─────────────────────────────────────────────────────

def _memoise(session_id: str, usage: UsageReading) -> None:
    with session_state(session_id) as st:
        st[_LAST_USAGE_KEY] = dataclasses.asdict(usage)


def _usage_from_memo(memo: dict) -> UsageReading:
    kwargs = {k: memo.get(k) for k in UsageReading.__dataclass_fields__}
    kwargs.setdefault("observed_at", 0.0)
    return UsageReading(**kwargs)


# ── /ar:cache slash-command dispatcher ───────────────────────────────

def _cmd_toggle(rest: list, session_id: str, target: bool, action: str = "block") -> str:
    # The /ar:ok scope grammar, minus counts: a toggle lasts a duration or perm.
    try:
        _ttl, uses, _perm = parse_scope_args(" ".join(rest))
    except ValueError as e:
        return f"ar:cache: {e}"
    if uses is not None:
        return "ar:cache: on/off takes a duration such as 5m or 1h, or perm; not a count."
    dur = _ttl
    set_cache_enabled(session_id, target, duration=dur, expired_prompt_action=action)
    word = ("enabled (warn only at prompt time)" if action == "warn" else "enabled") if target else "disabled"
    reply = f"ar:cache {word}{' for ' + ' '.join(rest) if dur else ''}."
    if not target:
        reply += f" Autorun stops checking the prompt cache. Your {_CACHING_UNAFFECTED}."
    if target and not any(getattr(CacheGuardConfig.load(session_id), ax.field) is not None for ax in _AXES):
        reply += (
            " Active: the prompt-time expiry check only. Tool-time thresholds"
            " are unset: /ar:cache set ratio|read|age <value>."
        )
    return reply


def _cmd_on(rest: list, session_id: str) -> str:
    return _cmd_toggle(rest, session_id, True)


def _cmd_off(rest: list, session_id: str) -> str:
    return _cmd_toggle(rest, session_id, False)


def _cmd_warn(rest: list, session_id: str) -> str:
    return _cmd_toggle(rest, session_id, True, action="warn")


def _cmd_set(rest: list, session_id: str) -> str:
    """Data-driven: /ar:cache set <axis> <value>. Adding a settable axis = 1 row in _AXES."""
    keys = ", ".join([*_AXES_SET_MAP, _EXPIRED_MIN_TOKENS_KEY, _NOTIFY_BEFORE_KEY])
    if len(rest) < 2:
        return f"ar:cache set: usage `/ar:cache set <key> <value>`. Keys: {keys}"
    axis, value = rest[0].lower(), rest[1]
    if axis == _EXPIRED_MIN_TOKENS_KEY:
        try:
            floor = parse_quantity(value, expect="tokens")
        except ValueError as e:
            return f"ar:cache set {axis}: {e}"
        if floor is PERMANENT:
            return f"ar:cache set {axis}: takes a token count such as 0, 100k or 200k."
        CacheGuardConfig.set_one(session_id, "expired_min_tokens", int(floor))
        return f"ar:cache threshold updated: {axis} = {value}"
    if axis == _NOTIFY_BEFORE_KEY:
        lead = 0.0 if value.lower() in ("off", "0") else parse_duration(value)
        if lead is None:
            return f"ar:cache set {axis}: cannot parse duration {value!r}. Try 10m, 5m, or off."
        CacheGuardConfig.set_one(session_id, "notify_before_seconds", lead)
        return f"ar:cache threshold updated: {axis} = {value}"
    ax = _AXES_SET_MAP.get(axis)
    if ax is None:
        return f"ar:cache set: unknown axis {axis!r}. Try: {keys}"
    try:
        if ax.parser == "duration":
            v = parse_duration(value)
            if v is None:
                return f"ar:cache set {axis}: cannot parse duration {value!r}. Try 5m, 10m, 1h."
        else:
            v = parse_quantity(value, expect=ax.parser)
            if ax.parser == "tokens":
                v = None if v is PERMANENT else int(v)  # type: ignore[arg-type]
        CacheGuardConfig.set_one(session_id, ax.field, v)
    except ValueError as e:
        return f"ar:cache set {axis}: {e}"
    return f"ar:cache threshold updated: {axis} = {value}"


def _cmd_ok(rest: list, session_id: str) -> str:
    desc = " ".join(rest) if rest else ""
    try:
        ttl, uses, perm = parse_scope_args(desc or None)
    except ValueError as e:
        return f"ar:cache ok: {e}"
    if not perm and ttl is None and uses is None:
        uses = 1
    grant_override(session_id, ttl_seconds=ttl, uses=None if perm else uses, permanent=perm)
    label = "permanent" if perm else (f"{uses} uses" if uses else f"{int(ttl)}s")
    return f"ar:cache override granted ({label})."


def _cmd_no(rest: list, session_id: str) -> str:
    _clear_overrides(session_id)
    return "ar:cache overrides cleared; gate re-armed."


def _cmd_status(rest: list, session_id: str, cli_type: str | None = None) -> str:
    return _render_status(session_id, cli_type)


_CACHE_HANDLERS: dict = {
    "": _cmd_status, "status": _cmd_status, "st": _cmd_status,
    "on": _cmd_on, "enable": _cmd_on,
    "off": _cmd_off, "disable": _cmd_off,
    "warn": _cmd_warn,
    "set": _cmd_set, "ok": _cmd_ok, "no": _cmd_no,
}


def cache_command(args: str, session_id: str, cli_type: str | None = None) -> str:
    """Dispatch /ar:cache subcommands. Grammar: [global|--global] on|warn|off|set|ok|no|status."""
    parts = (args or "").strip().split()
    sub = (parts[0] if parts else "").lower()
    if sub in _GLOBAL_WORDS:
        return "[global] " + cache_command(" ".join(parts[1:]), _GLOBAL_SESSION_ID, cli_type)
    fn = _CACHE_HANDLERS.get(sub)
    if fn is None:
        return f"ar:cache: unknown subcommand {sub!r}. Try: on, warn, off, set, ok, no, status"
    if fn is _cmd_status:
        return fn(parts[1:], session_id, cli_type)
    return fn(parts[1:], session_id)


def _safe_is_valid(gd: dict) -> bool:
    try:
        return ScopedAllow.from_dict(gd).is_valid()
    except Exception:
        return False


def _render_status(session_id: str, cli_type: str | None = None) -> str:
    """Pretty status — ONE filelock acquisition for all state reads."""
    with session_state(session_id) as st:
        s_toggle = st.get(_TOGGLE_KEY)
        s_thresh = st.get(_THRESHOLD_KEY)
        grants_raw = list(st.get(_GRANT_KEY, []))
        if session_id == _GLOBAL_SESSION_ID:
            g_toggle, g_thresh = s_toggle, s_thresh
            s_toggle, s_thresh = None, None
        else:
            with session_state(_GLOBAL_SESSION_ID) as gst:   # reentrant: 1 lock total
                g_toggle = gst.get(_TOGGLE_KEY)
                g_thresh = gst.get(_THRESHOLD_KEY)

    entry = _effective_entry(s_toggle)
    if entry is None:
        entry = _effective_entry(g_toggle)
    enabled = bool((entry or {}).get("enabled", False))
    action = _expired_prompt_action(entry)
    _fields = CacheGuardConfig.__dataclass_fields__
    merged: dict = {}
    for blob in (g_thresh, s_thresh):
        if isinstance(blob, dict):
            merged.update({k: v for k, v in blob.items() if k in _fields and v is not None})
    cfg = CacheGuardConfig(**merged)

    # The daemon runs this, so its own environment names whichever harness
    # started it; the caller passes the session's harness.
    cli = cli_type or detect_cli_type() or "claude"
    scope = "global" if session_id == _GLOBAL_SESSION_ID else "session"
    toggle_label = "enabled" if enabled else "disabled" if entry is not None else "disabled (default)"
    prompt_label = action or "off"
    if action == "block" and not _hold_opted_in(entry):
        prompt_label = "hold in Claude Code terminal and desktop; warn elsewhere"
    lines = [
        f"ar:cache [{scope}] — tool-time thresholds {toggle_label} — cli: {cli}",
        f"prompt-time expiry check: {prompt_label}"
        f"{' (default)' if entry is None else ''}, context of"
        f" {_expired_min_tokens(cfg):,} tokens or more",
        "cache lifetime: the session record's, else "
        + (f"{_duration_words(cfg.cache_age_max_seconds)} (your `age`)" if cfg.cache_age_max_seconds
           else f"an assumed {_duration_words(CONFIG['cache_guard_default_lifetime_seconds'])}"
           f" ({_duration_words(CONFIG['cache_guard_openai_assumed_lifetime_seconds'])} for OpenAI-backed records;"
           f" the OpenAI guess holds after {CONFIG['cache_guard_assumed_hold_factor']:g}x; the generic one never holds)"
           if CONFIG["cache_guard_default_lifetime_seconds"] else "none (no check)"),
        "thresholds:",
    ]
    lead = _notify_before_seconds(cfg)
    lines.insert(2, "desktop notification before expiry: "
                 + (f"{_duration_words(lead)} ahead, macOS and Linux" if lead and action else "off")
                 + "  ← /ar:cache set notify-before <duration|off>")
    configured = False
    for ax in _AXES:
        t = getattr(cfg, ax.field, None)
        if t is not None:
            fail = " [fail-open on Gemini]" if cli == "gemini" and not ax.gemini_ok else ""
            hint = f"  ← /ar:cache set {ax.set_key} <value>" if ax.set_key else ""
            lines.append(f"  {ax.status_fmt.format(t=t)}{fail}{hint}")
            configured = True
    if not configured:
        lines.append("  (none configured — /ar:cache set ratio|read|age <value>)")
    active = [ScopedAllow.from_dict(g) for g in grants_raw
              if isinstance(g, dict) and _safe_is_valid(g)]
    if active:
        lines.append(f"active overrides ({len(active)}):")
        for g in active:
            lines.append(f"  {g.status_label()}")
    else:
        lines.append("active overrides: none")
    if not enabled:
        lines.append("enable with: /ar:cache on   (optionally `/ar:cache on 1h` for a window)")
    return "\n".join(lines)
