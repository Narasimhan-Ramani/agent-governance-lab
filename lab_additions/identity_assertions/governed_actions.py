"""Policy change and resolution actions that take identity only from verified assertions.

The caller passes a token, never a name. Separation of duties is then checked
between verified principals, so typing someone else's name achieves nothing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .fake_idp import AssertionError_, FakeIdentityProvider


class Refused(Exception):
    pass


@dataclass
class PolicyChange:
    change_id: str
    window_minutes: int
    proposed_by: str
    approved_by: str | None = None


@dataclass
class GovernedStore:
    idp: FakeIdentityProvider
    resolver_grants: set[str] = field(default_factory=set)
    changes: dict[str, PolicyChange] = field(default_factory=dict)
    used_assertions: set[str] = field(default_factory=set)
    audit: list[tuple[str, str, str]] = field(default_factory=list)

    def _verify(self, token: object, role: str, now: datetime | None):
        try:
            who = self.idp.verify(token, role, now=now)
        except AssertionError_ as exc:
            self.audit.append(("refused", role, str(exc)))
            raise Refused(str(exc)) from exc
        if who.assertion_id in self.used_assertions:
            self.audit.append(("refused", role, "assertion already used"))
            raise Refused("assertion already used")
        self.used_assertions.add(who.assertion_id)
        return who

    def propose(self, change_id: str, window_minutes: int, token: object,
                now: datetime | None = None) -> PolicyChange:
        who = self._verify(token, "proposer", now)
        change = PolicyChange(change_id, window_minutes, proposed_by=who.principal)
        self.changes[change_id] = change
        self.audit.append(("proposed", who.principal, change_id))
        return change

    def approve(self, change_id: str, token: object, now: datetime | None = None) -> PolicyChange:
        who = self._verify(token, "approver", now)
        change = self.changes[change_id]
        if who.principal == change.proposed_by:
            self.audit.append(("refused", who.principal, "approver is the proposer"))
            raise Refused("approver is the proposer")
        change.approved_by = who.principal
        self.audit.append(("approved", who.principal, change_id))
        return change

    def resolve(self, escalation_id: str, change_id: str, token: object,
                now: datetime | None = None) -> str:
        who = self._verify(token, "resolver", now)
        change = self.changes[change_id]
        if who.principal not in self.resolver_grants:
            self.audit.append(("refused", who.principal, "no resolver grant"))
            raise Refused("no resolver grant")
        if who.principal in {change.proposed_by, change.approved_by}:
            self.audit.append(("refused", who.principal, "resolver made or approved the policy"))
            raise Refused("resolver made or approved the policy")
        self.audit.append(("resolved", who.principal, escalation_id))
        return who.principal
