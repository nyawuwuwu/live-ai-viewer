"""One volatile, operator-only message for the next eligible managed turn."""

from __future__ import annotations

import secrets
from collections import deque
from dataclasses import dataclass, field
from unicodedata import category, normalize

MESSAGE_TTL_SEC = 45.0
ECHO_GUARD_TTL_SEC = 300.0
MAX_ECHO_GUARDS = 32
MAX_SEQUENCE = (1 << 53) - 1


@dataclass(frozen=True)
class OwnerMessage:
    ident: str
    text: str = field(repr=False)
    deadline: float


@dataclass(frozen=True)
class _QuoteKey:
    # Normalized comparison data only, in memory. Never serialized or sent.
    folded: str = field(repr=False)
    content: str = field(repr=False)


def _quote_key(text: str) -> _QuoteKey:
    folded = "".join(normalize("NFKC", text).casefold().split())
    content = "".join(c for c in folded if c.isalnum() or category(c).startswith("S"))
    return _QuoteKey(folded, content)


def _matches_quote(note: _QuoteKey, reply: _QuoteKey) -> bool:
    if not note.folded or not reply.folded:
        return False
    if not note.content:  # A punctuation-only note is still private content.
        return note.folded in reply.folded
    # A complete note is private even at one character and even embedded in a
    # longer response. Prefer a missed public reply over a literal disclosure.
    return note.content in reply.content or (
        len(reply.content) >= 8 and reply.content in note.content
    )


def contains_private_quote(note: str, reply: str) -> bool:
    """Literal comparisons, not an attempt to detect every paraphrase."""
    return _matches_quote(_quote_key(note), _quote_key(reply))


MAX_RECEIPT_HISTORY = 8


class OwnerInbox:
    """One waiting message, per-message receipts and a small per-run literal guard."""

    def __init__(self):
        self.run = self.ident = self.reason = self.notice = ""
        self.sequence = 0
        self.state = "idle"
        self.delivered_to_cli = False
        self._pending: OwnerMessage | None = None
        self._history: deque[dict[str, str | int]] = deque(maxlen=MAX_RECEIPT_HISTORY)
        self._echo_guards: deque[tuple[float, _QuoteKey]] = deque(maxlen=MAX_ECHO_GUARDS)

    def _find_record(self, ident: str) -> dict[str, str | int] | None:
        if not ident:
            return None
        for row in reversed(self._history):
            if row["id"] == ident:
                return row
        return None

    def begin(self) -> None:
        self.__init__()
        self.run = secrets.token_urlsafe(18)

    def expire(self, now: float) -> None:
        if self._pending is not None and now >= self._pending.deadline:
            self.cancel_pending("expired")
        while self._echo_guards and now >= self._echo_guards[0][0]:
            self._echo_guards.popleft()

    def pending(self, now: float) -> bool:
        self.expire(now)
        return self._pending is not None

    def accept(self, sequence: int, ident: str, text: str, now: float) -> str:
        self.expire(now)
        # Even delayed duplicate HTTP requests can't create a second turn.
        if sequence == self.sequence and ident == self.ident:
            return "already_accepted"
        if sequence != self.sequence + 1:
            return "stale_owner_message"
        # Do not accept a new note while the prior one is still queued or
        # awaiting direct-API confirmation, or its receipt would be clobbered.
        if self._pending is not None or self.state == "sending":
            return "owner_message_pending"
        self.sequence, self.ident = sequence, ident
        self.state, self.reason, self.notice = "queued", "", ""
        self._pending = OwnerMessage(ident, text, now + MESSAGE_TTL_SEC)
        self._history.append({
            "sequence": sequence,
            "id": ident,
            "state": "queued",
            "reason": "",
            "notice": "",
        })
        return "accepted"

    def take(self, now: float, *, api: bool) -> OwnerMessage | None:
        self.expire(now)
        message, self._pending = self._pending, None
        if message is not None:
            if not api:
                # Survives end()/revoke: CLI history is reusable only for runs
                # that never received the operator's private note.
                self.delivered_to_cli = True
            next_state = "sending" if api else "forwarded"
            self.state = next_state
            if record := self._find_record(message.ident):
                record["state"] = next_state
                record["reason"] = ""
            key = _quote_key(message.text)
            # Repeated notes renew their protection without evicting distinct
            # live notes. Only verified handoffs invoke take().
            for old in self._echo_guards:
                if old[1] == key:
                    self._echo_guards.remove(old)
                    break
            self._echo_guards.append((now + ECHO_GUARD_TTL_SEC, key))
        return message

    def echo_matches(self, reply: str, now: float) -> bool:
        self.expire(now)
        if not self.run or not self._echo_guards or not reply:
            return False
        key = _quote_key(reply)
        return any(_matches_quote(note, key) for _, note in self._echo_guards)

    def mark_blocked_echo(self) -> None:
        if self.run:
            self.notice = "private_quote_blocked"
            for row in reversed(self._history):
                if row["state"] in {"forwarded", "sending", "unknown"}:
                    row["notice"] = "private_quote_blocked"
                    break

    def api_receipt(self, ident: str, received: bool) -> None:
        next_state = "forwarded" if received else "unknown"
        next_reason = "" if received else "model_unconfirmed"
        if record := self._find_record(ident):
            if record["state"] == "sending":
                record["state"] = next_state
                record["reason"] = next_reason
        if ident == self.ident and self.state == "sending":
            self.state = next_state
            self.reason = next_reason

    def cancel_pending(self, reason: str) -> None:
        if self._pending is not None:
            cancelled_id = self._pending.ident
            self._pending = None
            if record := self._find_record(cancelled_id):
                record["state"] = "not_sent"
                record["reason"] = reason
            if cancelled_id == self.ident:
                self.state, self.reason = "not_sent", reason

    def end(self, reason: str) -> None:
        self.cancel_pending(reason)
        if self.state == "sending":
            if record := self._find_record(self.ident):
                record["state"] = "unknown"
                record["reason"] = reason
            self.state, self.reason = "unknown", reason
        self.run = self.notice = ""
        self._echo_guards.clear()

    def receipt(self, now: float) -> dict[str, object]:
        self.expire(now)
        return dict(run=self.run, sequence=self.sequence, id=self.ident,
                    state=self.state, reason=self.reason, notice=self.notice,
                    recent=[dict(row) for row in self._history])
