"""Bind an approval to every argument of the action, not just its target.

The approval stores a hash of the canonical arguments. The executing service
recomputes it from the call it is about to make. Approve invoice 101 for 500,
pay invoice 101 for 5,000: the target matches, the hash does not.
Lab model with a fake payment call.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone


def canonical_hash(action: str, args: dict) -> str:
    payload = json.dumps({"action": action, "args": args}, sort_keys=True,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass
class Approval:
    approval_id: str
    action: str
    args_hash: str
    approved_by: str
    expires_at: datetime
    used: bool = False


class Refused(Exception):
    pass


@dataclass
class PaymentService:
    approvals: dict[str, Approval] = field(default_factory=dict)
    paid: list[dict] = field(default_factory=list)

    def approve(self, approval_id: str, args: dict, approved_by: str,
                ttl: timedelta = timedelta(hours=1), now: datetime | None = None) -> Approval:
        now = now or datetime.now(timezone.utc)
        a = Approval(approval_id, "pay_invoice", canonical_hash("pay_invoice", args),
                     approved_by, now + ttl)
        self.approvals[approval_id] = a
        return a

    def pay(self, approval_id: str, args: dict, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        a = self.approvals.get(approval_id)
        if a is None:
            raise Refused("no such approval")
        if a.used:
            raise Refused("approval already used")
        if now >= a.expires_at:
            raise Refused("approval expired")
        if canonical_hash("pay_invoice", args) != a.args_hash:
            raise Refused("arguments differ from what was approved")
        a.used = True
        self.paid.append(dict(args))
        return args
