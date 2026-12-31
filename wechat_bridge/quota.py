"""Per-user free video quota with a paid-unlock stub for later billing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.matching import canonical_chat_name, is_unknown_sender


def normalize_user_key(
    *,
    chat_name: str,
    sender: str,
    is_group: bool,
    event_id: str = "",
) -> str:
    if is_group:
        chat = canonical_chat_name(chat_name).casefold()
        member = canonical_chat_name(sender or "unknown").casefold() or "unknown"
        if is_unknown_sender(member):
            suffix = (event_id or "").strip() or "ephemeral"
            return f"group:{chat}:unknown:{suffix}"
        return f"group:{chat}:{member}"
    identity = canonical_chat_name(chat_name or sender)
    return f"private:{identity.casefold()}"


@dataclass(frozen=True)
class QuotaSnapshot:
    user_key: str
    free_limit: int
    free_used_count: int
    paid_credits: int
    remaining_free: int
    remaining_total: int
    updated_at: str


@dataclass(frozen=True)
class ConsumeResult:
    allowed: bool
    replayed: bool
    source: str
    snapshot: QuotaSnapshot


class PaidUnlockProvider(Protocol):
    def available(self) -> bool: ...

    def grant_credits(self, user_key: str, credits: int, *, reason: str) -> int: ...


class StubPaidUnlockProvider:
    """Placeholder for a future paid unlock flow. Admin grants still go through QuotaService."""

    def available(self) -> bool:
        return False

    def grant_credits(self, user_key: str, credits: int, *, reason: str) -> int:
        _ = (user_key, credits, reason)
        return 0


class QuotaService:
    def __init__(
        self,
        ledger: BridgeLedger,
        *,
        free_limit: int = 1,
        paid_unlock: PaidUnlockProvider | None = None,
    ):
        self.ledger = ledger
        self.free_limit = max(int(free_limit), 0)
        self.paid_unlock = paid_unlock or StubPaidUnlockProvider()

    def inspect(self, user_key: str) -> QuotaSnapshot:
        row = self.ledger.get_user_quota(user_key, free_limit=self.free_limit)
        return self._snapshot(row)

    def consume(self, user_key: str, event_id: str) -> ConsumeResult:
        outcome, row, source = self.ledger.consume_user_quota(
            user_key,
            event_id,
            free_limit=self.free_limit,
        )
        snapshot = self._snapshot(row)
        if outcome == "replayed":
            return ConsumeResult(allowed=True, replayed=True, source=source, snapshot=snapshot)
        if outcome == "consumed":
            return ConsumeResult(allowed=True, replayed=False, source=source, snapshot=snapshot)
        return ConsumeResult(allowed=False, replayed=False, source="exhausted", snapshot=snapshot)

    def grant_paid(self, user_key: str, credits: int, *, reason: str = "admin") -> QuotaSnapshot:
        amount = max(int(credits), 0)
        if amount and self.paid_unlock.available():
            granted = self.paid_unlock.grant_credits(user_key, amount, reason=reason)
            amount = max(int(granted), 0)
        row = self.ledger.grant_paid_credits(
            user_key,
            amount,
            free_limit=self.free_limit,
            reason=reason,
        )
        return self._snapshot(row)

    def reset(self, user_key: str) -> QuotaSnapshot:
        row = self.ledger.reset_user_quota(user_key, free_limit=self.free_limit)
        return self._snapshot(row)

    def _snapshot(self, row: dict) -> QuotaSnapshot:
        free_limit = int(row.get("free_limit") or self.free_limit)
        free_used = int(row.get("free_used_count") or 0)
        paid = int(row.get("paid_credits") or 0)
        remaining_free = max(free_limit - free_used, 0)
        return QuotaSnapshot(
            user_key=str(row["user_key"]),
            free_limit=free_limit,
            free_used_count=free_used,
            paid_credits=paid,
            remaining_free=remaining_free,
            remaining_total=remaining_free + max(paid, 0),
            updated_at=str(row.get("updated_at") or ""),
        )
