"""Walkthrough of event_dedupe.durable, runnable in one command.

    python -m event_dedupe.demo_durable
    python -m event_dedupe.demo_durable --db demo.db   # keep the SQLite file

It replays the situations from the README against a real SQLite file and a
fake payment gateway, prints what the handler decided at each step, and
checks at the end that the gateway charged each invoice exactly once.

Lab model only: SQLite and fakes on one machine, no Azure, no real gateway.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from event_dedupe.durable import (
    DurablePaymentHandler,
    DurableStore,
    IdempotentGateway,
    Invoice,
    SystemOfRecord,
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

    print("\nPayments table")
    for invoice_id in ("INV-100", "INV-200", "INV-300"):
        key = payment_key_for("SUP-1", invoice_id, "settle")
        print(f"   {key:<34} status={store.status(key):<8} attempts={store.attempts(key)}")

    print("\nRejected-duplicate log (the audit trail)")
    for row in store.rejections():
        print(f"   {row['reason']:<18} event={row['event_id']:<3} key={row['key']}")

    charged: List[Optional[str]] = [c.invoice_id for c in gateway.charges]
    store.close()

    expected = ["INV-100", "INV-200", "INV-300"]
    print(f"\nGateway charged: {charged}")
    if sorted(c for c in charged if c) == expected:
        print("OK: three invoices, three charges, nothing paid twice.")
        return 0
    print("FAIL: an invoice was paid twice or not at all.")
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
