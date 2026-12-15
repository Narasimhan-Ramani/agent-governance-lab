"""Walkthrough of event_dedupe.durable, runnable in one command.

    python -m event_dedupe.demo_durable
    python -m event_dedupe.demo_durable --db demo.db   # keep the SQLite file

It replays the situations from the README against a real SQLite file and a
fake payment gateway, prints what the handler decided at each step, and
checks at the end that every invoice was charged exactly once and that the
one payment nobody could resolve was escalated, notified, closed by a named
person, and then paid once.

Lab model only: SQLite and fakes on one machine, no Azure, no real gateway.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from event_dedupe.durable import (
    FAILED,
    DurablePaymentHandler,
    DurableStore,
    IdempotentGateway,
    Invoice,
    SystemOfRecord,
    deliver_notifications,
    payment_key_for,
)


class Clock:
    """Controllable clock so the demo can jump forward 25 hours instantly."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


def make_event(event_id: str, invoice_id: str, amount: float, supplier_id: str = "SUP-1") -> dict:
    return {
        "id": event_id,
        "source": "/erp/invoices",
        "data": {"invoice_id": invoice_id, "supplier_id": supplier_id, "amount": amount},
    }


def run(db_path: Path) -> int:
    clock = Clock()
    store = DurableStore(db_path, clock)
    record = SystemOfRecord(
        [
            Invoice("INV-100", "SUP-1", 250.0),
            Invoice("INV-200", "SUP-1", 400.0),
            Invoice("INV-300", "SUP-1", 75.0),
            Invoice("INV-400", "SUP-1", 120.0),
            Invoice("INV-500", "SUP-1", 60.0),
        ]
    )
    gateway = IdempotentGateway()
    handler = DurablePaymentHandler(store, record, gateway)

    step = 0

    def show(description: str, outcome: str) -> None:
        nonlocal step
        step += 1
        print(f"{step}. {description}")
        print(f"   -> {outcome:<17} (gateway charges so far: {len(gateway.charges)})")

    show("INV-100, event e1, first delivery", handler.handle(make_event("e1", "INV-100", 250.0)))

    clock.advance(hours=25)
    show(
        "INV-100, event e1 redelivered 25 hours later",
        handler.handle(make_event("e1", "INV-100", 250.0)),
    )

    show(
        "INV-100 re-published under a new event ID e2",
        handler.handle(make_event("e2", "INV-100", 250.0)),
    )

    gateway.next_failures = ["timeout_after"]
    show(
        "INV-200, event e3: gateway charges, then the response times out",
        handler.handle(make_event("e3", "INV-200", 400.0)),
    )

    show(
        "INV-200, event e3 redelivered: handler asks the gateway before paying",
        handler.handle(make_event("e3", "INV-200", 400.0)),
    )

    gateway.next_failures = ["decline"]
    show(
        "INV-300, event e4: gateway declines (nothing charged)",
        handler.handle(make_event("e4", "INV-300", 75.0)),
    )

    show("INV-300, event e4 redelivered: safe to retry", handler.handle(make_event("e4", "INV-300", 75.0)))

    print("\nTwo timeouts that nobody redelivers")
    gateway.next_failures = ["timeout_after"]
    show(
        "INV-400, event e5: gateway charges, then times out",
        handler.handle(make_event("e5", "INV-400", 120.0)),
    )
    gateway.next_failures = ["timeout_before"]
    show(
        "INV-500, event e6: gateway times out before charging",
        handler.handle(make_event("e6", "INV-500", 60.0)),
    )

    clock.advance(minutes=31)
    result = handler.sweep()
    print("\nSweep, 31 minutes later (threshold 30 minutes)")
    print(f"   reconciled by asking the gateway: {result.reconciled or 'none'}")
    print(f"   escalated to a named person:      {result.escalated or 'none'}")

    again = handler.sweep()
    print("Sweep again, straight after")
    print(f"   escalated: {again.escalated or 'none'}   already escalated: {again.already_escalated or 'none'}")

    notified: List[str] = []

    def notify(message: Dict[str, object]) -> None:
        notified.append(str(message["payment_key"]))
        print(
            f"   NOTIFY ops: invoice {message['invoice_id']}, amount {message['amount']}, "
            f"unknown since {message['unknown_since']}"
        )

    print("\nNotification outbox")
    first_delivery = deliver_notifications(store, notify)
    second_delivery = deliver_notifications(store, notify)
    print(f"   delivered: {len(first_delivery['sent'])}, delivered on a second call: {len(second_delivery['sent'])}")

    key500 = payment_key_for("SUP-1", "INV-500", "settle")
    print("\nA person closes the escalated payment")
    handler.resolve_unknown(
        key500, FAILED, "a.finance", "Bank statement shows no debit for INV-500"
    )
    print("   a.finance resolved INV-500 as failed, with evidence")
    show(
        "INV-500, event e6 redelivered: the retry pays, because the person confirmed nothing was charged",
        handler.handle(make_event("e6", "INV-500", 60.0)),
    )

    print("\nPayments table")
    for invoice_id in ("INV-100", "INV-200", "INV-300", "INV-400", "INV-500"):
        key = payment_key_for("SUP-1", invoice_id, "settle")
        print(
            f"   {key:<34} status={store.status(key):<8} attempts={store.attempts(key)} "
            f"won by {store.claimed_by(key)}"
        )

    print("\nRejected-duplicate log (the audit trail; append-only)")
    for row in store.rejections():
        event = row["event_id"] or "-"
        winner = row["winning_event_id"] or "-"
        print(f"   {row['reason']:<20} event={event:<3} winner={winner:<3} key={row['key']}")

    print("\nEscalations")
    for row in store.escalations():
        print(f"   {row['reason']:<22} key={row['payment_key']}")

    print("\nResolutions")
    for row in store.resolutions():
        print(f"   {row['resolution']:<7} by {row['resolved_by']:<10} key={row['payment_key']}")
        print(f"           evidence: {row['evidence']}")

    print("\nNotifications")
    for row in store.notifications():
        print(f"   {row['status']:<7} attempts={row['attempts']} key={row['payment_key']}")

    charged: List[Optional[str]] = [c.invoice_id for c in gateway.charges]
    escalated_keys = [e["payment_key"] for e in store.escalations()]
    resolutions = store.resolutions()
    notifications = store.notifications()
    store.close()

    expected_charged = ["INV-100", "INV-200", "INV-300", "INV-400", "INV-500"]
    print(f"\nGateway charged: {charged}")
    ok = (
        sorted(c for c in charged if c) == expected_charged
        and escalated_keys == [key500]
        and notified == [key500]
        and [r["resolved_by"] for r in resolutions] == ["a.finance"]
        and [n["status"] for n in notifications] == ["sent"]
    )
    if ok:
        print(
            "OK: five invoices charged once each; the unresolved timeout was escalated, "
            "notified once, closed by a named person, then paid once."
        )
        return 0
    print("FAIL: an invoice was paid twice or not at all, or the escalation did not run as expected.")
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Walkthrough of event_dedupe.durable")
    parser.add_argument(
        "--db",
        metavar="PATH",
        help="keep the SQLite file at PATH (must not exist yet). Default: a temporary file.",
    )
    args = parser.parse_args(argv)

    if args.db:
        path = Path(args.db)
        if path.exists():
            print(f"error: {path} already exists. Delete it or choose another path.", file=sys.stderr)
            return 2
        return run(path)

    with tempfile.TemporaryDirectory() as tmp:
        return run(Path(tmp) / "demo.db")


if __name__ == "__main__":
    raise SystemExit(main())
