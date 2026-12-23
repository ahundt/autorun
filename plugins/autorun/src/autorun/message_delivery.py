"""Show an informational hook message once, then only every Nth time it recurs."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import time

from .config import (
    CONFIG,
    MESSAGE_DEDUP_DEFAULT_ENTRY_CAP,
    MESSAGE_DEDUP_DEFAULT_REPEAT_EVERY_MATCHES,
)
from .session_manager import SessionPersistenceError, state_failure_is_contention

logger = logging.getLogger(__name__)

_STATE_FIELD = "message_delivery_claims"
_CLAIM_FIELD_COUNT = 2
_DIGEST_SIZE_BYTES = 16


def _lock_attempt_seconds() -> float:
    return float(CONFIG.get("hook_state_lock_timeout_seconds", 0.5))


def _retry_budget_allows_another_attempt(ctx) -> bool:
    """Is there room in the hook's own deadline for one more lock attempt?

    Retrying is only safe inside a hook that told us when its wrapper gives up.
    Without that instant this returns False and the caller keeps the historic
    fail-open behaviour, because guessing a budget is how a hook overruns its
    wrapper and gets killed before it can answer at all.
    """
    deadline = getattr(ctx, "deadline_monotonic", None)
    if deadline is None:
        return False
    remaining = deadline - time.monotonic()
    # One full attempt plus the margin that keeps the response writable.
    return remaining > _lock_attempt_seconds() * 2


@dataclass(frozen=True)
class MessageDelivery:
    """Opt-in repeat limit for one informational message.

    ``identity`` names the notice. Event, harness and channels are added to it
    so unrelated deliveries cannot suppress one another. A changed text under
    the same identity always shows.
    """

    category: str
    identity: str
    repeat_every_matches: int | None = None
    channels: tuple[str, ...] = ("human", "ai")


def _delivery_enabled(delivery: MessageDelivery) -> bool:
    if not CONFIG.get("message_dedup_enabled", True):
        return False
    categories = CONFIG.get("message_dedup_categories", {})
    return isinstance(categories, dict) and categories.get(delivery.category) is True


def _repeat_every_matches(delivery: MessageDelivery) -> int:
    """Recurrences until the message shows again; 0 never shows it, -1 is invalid."""
    value = delivery.repeat_every_matches
    if value is None:
        value = CONFIG.get("message_dedup_repeat_every_matches", MESSAGE_DEDUP_DEFAULT_REPEAT_EVERY_MATCHES)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else -1


def _entry_cap() -> int | None:
    value = CONFIG.get(
        "message_dedup_max_entries_per_session",
        MESSAGE_DEDUP_DEFAULT_ENTRY_CAP,
    )
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        logger.warning(
            "message_dedup_max_entries_per_session must be an integer greater than 0, got %r; repeats are not limited for this call",
            value,
        )
        return None
    return value


def _digest(*parts: str) -> str:
    payload = "\x00".join(parts).encode("utf-8", errors="surrogatepass")
    return hashlib.blake2b(payload, digest_size=_DIGEST_SIZE_BYTES).hexdigest()


def forget_message_deliveries(ctx) -> None:
    """Let every message show again: a compaction dropped the earlier copies."""
    try:
        if ctx.state_get(_STATE_FIELD, {}):
            ctx.state_set(_STATE_FIELD, {})
    except SessionPersistenceError as exc:
        logger.warning("Message claims were not cleared after compaction: %s", exc)


def claim_message_delivery(
    ctx,
    delivery: MessageDelivery,
    message: str,
) -> bool:
    """Return whether to show ``message`` now.

    It shows the first time, when its text changed, and on every
    ``repeat_every_matches``-th recurrence. The count is of recurrences and not of
    seconds because models differ several-fold in tool calls per minute.

    Disabled, invalid, empty, or persistence-failed claims return ``True``:
    duplication is preferable to losing an informational warning. Callers must
    never use this helper for deny/block/ask responses, failures, state
    transitions, command replies, or Stop-generation instructions.
    """

    repeat_every_matches = _repeat_every_matches(delivery)
    if repeat_every_matches == 0:
        return False
    if not message or not _delivery_enabled(delivery):
        return True
    cap = _entry_cap()
    if repeat_every_matches < 0 or cap is None:
        return True
    key = _digest(
        delivery.category,
        delivery.identity,
        str(getattr(ctx, "event", "")),
        str(getattr(ctx, "cli_type", "")),
        "\x1f".join(delivery.channels),
    )
    text = _digest(message)
    outcome = {"deliver": True}

    def claim(current):
        # Entries an older build wrote ([claimed_at, expires_at]) are dropped.
        shown = {
            name: list(entry)
            for name, entry in (current if isinstance(current, dict) else {}).items()
            if isinstance(entry, (list, tuple))
            and len(entry) == _CLAIM_FIELD_COUNT
            and isinstance(entry[0], str)
            and isinstance(entry[1], int)
        }
        prior_text, withheld = shown.pop(key, (None, 0))
        outcome["deliver"] = prior_text != text or withheld + 1 >= repeat_every_matches
        # Re-inserted last, so the entry dropped at the cap is the least recent.
        shown[key] = [text, 0 if outcome["deliver"] else withheld + 1]
        while len(shown) > cap:
            shown.pop(next(iter(shown)))
        return shown

    while True:
        try:
            ctx.state_update(_STATE_FIELD, claim, {})
            break
        except SessionPersistenceError as exc:
            # Contention is not a failed claim, it is a claim that never ran:
            # nothing was read and nothing written, so no other process learned
            # anything from this one either. Failing open here means every
            # process that merely queued for the lock delivers, which turns one
            # warning into as many copies as there are concurrent hooks. Retry
            # while this hook's own deadline leaves room for another attempt.
            if state_failure_is_contention(exc) and _retry_budget_allows_another_attempt(ctx):
                continue
            # Out of budget, or a genuine persistence failure. Deliver: a
            # duplicated informational message is preferable to a lost one,
            # which is the long-standing contract of this helper.
            logger.warning(
                "Message claim was not persisted; delivering fail-open: %s",
                exc,
            )
            return True
    return outcome["deliver"]


__all__ = ["MessageDelivery", "claim_message_delivery", "forget_message_deliveries"]
