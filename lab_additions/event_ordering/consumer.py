"""Apply order events by business version, not arrival order.

A broker (Service Bus sessions included) keeps the order events arrived in.
If two producers publish for the same order, arrival order can be wrong.
Each event carries a per-order version; the consumer applies only the next one,
parks anything early, and ignores anything already applied.
Lab model: in memory, no real broker.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class OrderEvent:
    order_id: str
    version: int
    status: str


ALLOWED = {None: {"Created"}, "Created": {"Paid"}, "Paid": {"Shipped"}, "Shipped": set()}


@dataclass
class OrderConsumer:
    applied_version: dict[str, int] = field(default_factory=dict)
    status: dict[str, str] = field(default_factory=dict)
    parked: dict[str, dict[int, OrderEvent]] = field(default_factory=dict)
    log: list[tuple[str, str, int]] = field(default_factory=list)

    def receive(self, event: OrderEvent) -> list[OrderEvent]:
        current = self.applied_version.get(event.order_id, 0)
        if event.version <= current:
            self.log.append(("duplicate_ignored", event.order_id, event.version))
            return []
        if event.version > current + 1:
            self.parked.setdefault(event.order_id, {})[event.version] = event
            self.log.append(("parked_early", event.order_id, event.version))
            return []
        applied = [self._apply(event)]
        waiting = self.parked.get(event.order_id, {})
        while (nxt := waiting.pop(self.applied_version[event.order_id] + 1, None)):
            applied.append(self._apply(nxt))
        return applied

    def _apply(self, event: OrderEvent) -> OrderEvent:
        prev = self.status.get(event.order_id)
        if event.status not in ALLOWED[prev]:
            raise ValueError(f"illegal transition {prev} -> {event.status}")
        self.status[event.order_id] = event.status
        self.applied_version[event.order_id] = event.version
        self.log.append(("applied", event.order_id, event.version))
        return event

    def stuck(self) -> dict[str, list[int]]:
        """Orders with parked events that never got their predecessor."""
        return {k: sorted(v) for k, v in self.parked.items() if v}
